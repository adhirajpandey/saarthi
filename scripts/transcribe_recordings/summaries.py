"""Write checked Markdown summaries from the recording catalog."""

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
from bisect import bisect_right
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import closing, nullcontext
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from time import monotonic

from . import alerts

LOCAL = timezone(timedelta(hours=5, minutes=30))
PROMPT = "{system_prompt}"
TITLE = re.compile(r"# (\S[^\n]*)")
BRACKETS = re.compile(r"\[[^\[\]\n]*\d:\d[^\[\]\n]*\]")
TIME = re.compile(r"\d+(?::\d{1,2}){1,2}")
ACCOUNT_ERROR = re.compile(
    r"\b(?:quota|rate.limit|usage.limit|hit (?:your|the) (?:[\w-]+ )?limit|limit reached|"
    r"limit exceeded|not logged in|log[ -]?in|sign[ -]?in|signed out|"
    r"unauthenticated|authentication (?:failed|required)|unauthorized)\b",
    re.I,
)


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def transcript_lines(db, recording):
    return [
        (time, text) for time, text in db.execute(
            "select time,text from passages where recording=? order by rowid", (recording,)
        )
    ]


def transcript_hash(lines):
    return hashlib.sha256(json.dumps(lines, ensure_ascii=False).encode()).hexdigest()[:16]


def summary_path(folder, recording):
    path = Path(recording)
    if path.is_absolute() or ".." in path.parts or not path.name:
        raise ValueError("invalid recording path")
    return folder / path.with_suffix(".md")


def parse_summary(content, recording):
    opening, _, rest = content.partition("\n")
    header, end, body = rest.partition("\n---\n")
    if opening != "---" or not end:
        raise ValueError("invalid summary header")
    fields = {}
    for line in header.splitlines():
        key, _, value = line.partition(": ")
        if key in fields:
            raise ValueError("duplicate summary field")
        fields[key] = json.loads(value)
    title = TITLE.fullmatch(body.partition("\n")[0])
    if not title or fields.get("recording") != recording:
        raise ValueError("invalid summary title or recording")
    for key in ("transcript", "written_by", "written_on"):
        if not isinstance(fields.get(key), str) or not fields[key].strip():
            raise ValueError("missing summary metadata")
    if not re.fullmatch(r"[0-9a-f]{16}", fields["transcript"]):
        raise ValueError("invalid transcript hash")
    if "place" in fields and not isinstance(fields["place"], str):
        raise ValueError("invalid summary place")
    return fields, title[1].rstrip(), body


def clock(total):
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes:02}:{seconds:02}"


def tidy(text, times):
    def replace(match):
        seconds = sum(int(part) * 60**i for i, part in enumerate(reversed(match[0].split(":"))))
        return clock(times[max(bisect_right(times, seconds) - 1, 0)])

    return BRACKETS.sub(lambda bracket: TIME.sub(replace, bracket[0]), text)


def place_at(db, places, start, end):
    if db is None:
        return None
    margin = timedelta(minutes=15)
    points = db.execute(
        """select latitude, longitude from me_locations
           where julianday(recorded_at) between julianday(?) and julianday(?)""",
        ((start - margin).isoformat(), (end + margin).isoformat()),
    ).fetchall()
    if not points:
        return None
    for name, latitude, longitude, radius in places:
        lat, lon = map(math.radians, (latitude, longitude))
        inside = 0
        for point_lat, point_lon in points:
            point_lat, point_lon = map(math.radians, (point_lat, point_lon))
            chord = (
                math.sin((point_lat - lat) / 2) ** 2
                + math.cos(lat) * math.cos(point_lat) * math.sin((point_lon - lon) / 2) ** 2
            )
            distance = 12_742_000 * math.asin(math.sqrt(min(1, chord)))
            inside += distance <= radius
        if inside * 5 > len(points) * 3:
            return name
    return "elsewhere"


class AccountUnavailable(Exception):
    pass


def call(args, body, timeout, stop):
    """Run the model command once; return None if it takes too long."""
    with tempfile.TemporaryDirectory() as cwd, subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", cwd=cwd, start_new_session=True,
    ) as process:
        deadline = monotonic() + timeout
        payload = body
        while True:
            try:
                stdout, stderr = process.communicate(payload, timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                payload = None
                if stop.is_set() or monotonic() >= deadline:
                    # Kill the whole group, so no child keeps the pipes and the job lock open.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.kill()
                    process.communicate()
                    if stop.is_set():
                        raise AccountUnavailable from None
                    return None
    return process.returncode, stdout, stderr


def ask(command, system, body, stop):
    if stop.is_set():
        raise AccountUnavailable
    args = [arg.replace(PROMPT, system) for arg in command]
    # Give each try 5 minutes plus one second for every 200 input characters.
    timeout = min(30 * 60, 5 * 60 + len(body) / 200)
    output = call(args, body, timeout, stop)
    if output is None:
        print("model command timed out; retrying once", file=sys.stderr, flush=True)
        output = call(args, body, timeout, stop)
    if output is None:
        raise ValueError("model command timed out")
    returncode, stdout, stderr = output
    try:
        reply = json.loads(stdout)
    except ValueError:
        reply = None
    result = reply.get("result") if isinstance(reply, dict) else None
    if returncode or not result or not isinstance(result, str) or reply.get("is_error"):
        if ACCOUNT_ERROR.search(f"{stderr}\n{result if isinstance(result, str) else stdout}"):
            stop.set()
            raise AccountUnavailable
        raise ValueError("model command returned an error or an invalid JSON reply")
    if reply.get("stop_reason") not in (None, "end_turn"):
        raise ValueError("model reply was cut off")
    text = result.strip()
    if not TITLE.fullmatch(text.partition("\n")[0]):
        if ACCOUNT_ERROR.search(text):
            stop.set()
            raise AccountUnavailable
        raise ValueError("model reply must start with a Markdown title")
    return text


def write_summary(folder, target, fields, text):
    if not target.parent.resolve().is_relative_to(folder):
        raise ValueError("a link leads out of the summaries folder")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(
        dir=target.parent, mode="w", encoding="utf-8", delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write("---\n")
            for key, value in fields.items():
                stream.write(f"{key}: {json.dumps(value, ensure_ascii=False)}\n")
            stream.write(f"---\n{text}\n")
            stream.close()
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def summarize(job, folder, command, prompts, writer, people, stop):
    recording, lines, fields, target = job
    minutes = recording["minutes"]
    facts = [
        f"Started {fields['started']} ({LOCAL.tzname(None)}).",
        f"{minutes:.0f} minutes." if minutes >= 1 else "Under a minute.",
        f"Recorded on the {fields['source']}.",
    ]
    if fields.get("place"):
        facts.append(f"Place, from the phone's location: {fields['place']}.")
    if fields.get("speech_may_be_missing"):
        facts.append("Some speech may be missing.")
    transcript = "\n\n".join(f"[{clock(t)}] {text}" for t, text in lines)
    body = (
        f"<recording>\n{' '.join(facts)}\n</recording>\n\n"
        f"<background>\n{people}\n</background>\n\n<transcript>\n{transcript}\n</transcript>"
    )
    try:
        draft = ask(command, prompts[0], body, stop)
        final = ask(command, prompts[1], f"{body}\n\n<summary>\n{draft}\n</summary>", stop)
        if stop.is_set():
            return None
        text = tidy(final, sorted({t for t, _ in lines}))
        fields.update(written_by=writer, written_on=date.today().isoformat())
        write_summary(folder, target, fields, text)
    except AccountUnavailable:
        return None
    except OSError:
        return f"{recording['path']}: failed to run the model command or write the summary"
    except ValueError as exc:
        return f"{recording['path']}: {exc}"
    print(f"{recording['path']}: summary written", flush=True)
    return None


def report(future):
    error = future.result()
    if error:
        print(error, file=sys.stderr)
    return bool(error)


def candidates(db, folder, args):
    rows = db.execute(
        """select path,source,started,minutes,status from recordings
           where status in ('transcribed','review') order by started desc,path"""
    ).fetchall()
    spans = {}
    for row in rows:
        start = datetime.fromisoformat(row["started"])
        if start.tzinfo is None:
            start = start.replace(tzinfo=LOCAL)
        spans[row["path"]] = start, start + timedelta(minutes=row["minutes"])
    count = 0
    for row in rows:
        if args.limit is not None and count >= args.limit:
            break
        recording = row["path"]
        day = date.fromisoformat(row["started"][:10])
        if not args.since <= day <= args.to:
            continue
        if args.only and not any(" ".join(part.split()) in " ".join(recording.split()) for part in args.only):
            continue
        lines = transcript_lines(db, recording)
        if not any(text.strip() for _, text in lines):
            continue
        digest = transcript_hash(lines)
        target = summary_path(folder, recording)
        try:
            fields, _, _ = parse_summary(target.read_text(encoding="utf-8"), recording)
            if fields["transcript"] == digest:
                continue
        except (OSError, ValueError):
            pass
        count += 1
        yield row, lines, digest, target, spans


def run(db, folder, args, env):
    command = json.loads(env["SUMMARY_COMMAND"])
    if (
        not isinstance(command, list) or not command
        or not all(isinstance(arg, str) for arg in command)
        or not command[0] or not any(PROMPT in arg for arg in command)
    ):
        raise ValueError(f"SUMMARY_COMMAND must be a JSON argument list containing {PROMPT}")
    owner, writer = env["SUMMARY_OWNER"], env["SUMMARY_WRITTEN_BY"]
    if not owner.strip() or not writer.strip():
        raise ValueError("SUMMARY_OWNER and SUMMARY_WRITTEN_BY must be nonempty")
    prompts = [
        Path(__file__).with_name(name).read_text(encoding="utf-8").replace("{owner}", owner)
        for name in ("summary-write.md", "summary-check.md")
    ]
    people = (
        Path(env["SUMMARY_PEOPLE_FILE"]).read_text(encoding="utf-8")
        if env.get("SUMMARY_PEOPLE_FILE") else ""
    )
    places = []
    if env.get("SUMMARY_PLACES_FILE"):
        try:
            entries = json.loads(Path(env["SUMMARY_PLACES_FILE"]).read_text(encoding="utf-8"))
            places = [
                (entry["name"], float(entry["latitude"]), float(entry["longitude"]),
                 float(entry["radius_meters"])) for entry in entries
            ]
        except (ValueError, TypeError, KeyError):
            raise ValueError("invalid SUMMARY_PLACES_FILE") from None
    locations = (
        closing(readonly(Path(env["SUMMARY_LOCATION_DB"])))
        if env.get("SUMMARY_LOCATION_DB") else nullcontext()
    )
    stop = Event()
    failed = False
    with locations as location_db, ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = set()
        for row, lines, digest, target, spans in candidates(db, folder, args):
            if stop.is_set():
                break
            start, end = spans[row["path"]]
            fields = {
                "recording": row["path"], "started": row["started"][:16],
                "minutes": round(row["minutes"], 1), "source": row["source"],
            }
            place = place_at(location_db, places, start, end)
            if place:
                fields["place"] = place
            if row["status"] == "review":
                fields["speech_may_be_missing"] = True
            same = [
                path for path, (other_start, other_end) in spans.items()
                if path != row["path"]
                and min(end, other_end) - max(start, other_start) > timedelta(minutes=1)
            ]
            if same:
                fields["recorded_at_the_same_time"] = same
            fields["transcript"] = digest
            pending.add(pool.submit(
                summarize, (row, lines, fields, target), folder, command, prompts, writer, people,
                stop,
            ))
            if len(pending) == args.workers:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    failed = report(future) or failed
        for future in as_completed(pending):
            failed = report(future) or failed
    if stop.is_set():
        print("The model account is out of quota or signed out.", file=sys.stderr)
    if state_dir := env.get("TRANSCRIPTION_STATE_DIR"):
        alerts.record_summary_account(Path(state_dir), stop.is_set())
    return int(failed or stop.is_set())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", action="append", help="filter by a recording path substring")
    parser.add_argument("--from", dest="since", type=date.fromisoformat, default=os.getenv("SUMMARY_FROM"))
    parser.add_argument("--to", type=date.fromisoformat, default=date.max)
    parser.add_argument("--limit", type=int, default=os.getenv("SUMMARY_LIMIT"))
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.since is None:
        parser.error("set SUMMARY_FROM or pass --from")
    if args.workers < 1 or (args.limit is not None and args.limit < 0) or args.since > args.to:
        parser.error("invalid date range, limit or worker count")
    env = os.environ
    try:
        Path(env["RECORDINGS_DIR"]).resolve(strict=True)
        transcripts = Path(env["TRANSCRIPTS_DIR"]).resolve()
        folder = Path(env["SUMMARIES_DIR"]).resolve()
        if folder.is_relative_to(transcripts) or transcripts.is_relative_to(folder):
            raise ValueError("summaries need their own folder, apart from the transcripts")
        with closing(readonly(transcripts / "recordings.db")) as db:
            db.row_factory = sqlite3.Row
            if args.dry_run:
                count = 0
                for row, *_ in candidates(db, folder, args):
                    print(f"Would write {row['path']}")
                    count += 1
                print(f"{count} to write")
                return 0
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (folder / ".summaries.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise SystemExit("another summary run is active") from None
                return run(db, folder, args, env)
    except KeyError as exc:
        parser.error(f"missing setting {exc.args[0]}")
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"Summary run failed: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())

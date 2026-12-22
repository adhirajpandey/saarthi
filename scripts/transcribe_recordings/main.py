"""Transcribe new recordings once, within a monthly budget."""

import argparse
import fcntl
import hashlib
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import alerts, audio, library, providers

SETTLE_SECONDS = 120
UNFINISHED = (".old", ".partial", ".part", ".tmp", ".inprogress")


@dataclass
class Settings:
    recordings: Path
    transcripts: Path
    routes: dict[Path, tuple[str, str]]
    budget: int  # paise for each calendar month
    terms: list[str] = field(default_factory=list)
    monthly_budgets: dict[str, int] = field(default_factory=dict)

    @classmethod
    def load(cls):
        env = os.environ
        routes = {}
        for folder, engine in json.loads(env["TRANSCRIPTION_ROUTES"]).items():
            provider, _, model = engine.partition("/")
            path = Path(folder)
            if provider not in providers.ADAPTERS or not model:
                raise SystemExit(f"unknown engine: {engine}")
            if path.is_absolute() or ".." in path.parts:
                raise SystemExit(f"route must be inside the recordings folder: {folder}")
            routes[path] = (provider, model)
        terms = []
        if env.get("TRANSCRIPTION_TERMS_FILE"):
            lines = Path(env["TRANSCRIPTION_TERMS_FILE"]).read_text().splitlines()
            terms = [line.strip() for line in lines if line.strip()]
        try:
            monthly_budgets = json.loads(env.get("TRANSCRIPTION_MONTHLY_BUDGETS_PAISE", "{}"))
            if not isinstance(monthly_budgets, dict):
                raise ValueError
            for month, budget in monthly_budgets.items():
                if (
                    len(month) != 7
                    or datetime.strptime(month, "%Y-%m").strftime("%Y-%m") != month
                    or type(budget) is not int
                    or budget < 0
                ):
                    raise ValueError
        except ValueError:
            raise SystemExit("invalid TRANSCRIPTION_MONTHLY_BUDGETS_PAISE") from None
        settings = cls(
            recordings=Path(env["RECORDINGS_DIR"]).resolve(strict=True),
            transcripts=Path(env["TRANSCRIPTS_DIR"]).resolve(),
            routes=routes,
            budget=int(env["TRANSCRIPTION_BUDGET_PAISE"]),
            terms=terms,
            monthly_budgets=monthly_budgets,
        )
        if settings.transcripts in {settings.recordings / folder for folder in routes}:
            raise SystemExit("transcripts need their own folder")
        if settings.budget < 0:
            raise SystemExit("invalid budget")
        return settings


def open_db(folder):
    db = sqlite3.connect(folder / "jobs.sqlite3")
    db.executescript("""
    create table if not exists activation(start real primary key);
    create table if not exists jobs(hash text primary key,cost integer,data text);
    create table if not exists files(path text primary key,size integer,mtime integer,hash text);
    """)
    return db


def inventory(settings):
    for folder, engine in settings.routes.items():
        directory = settings.recordings / folder
        if not directory.is_dir() or directory.resolve() != directory:
            continue
        for path in sorted(directory.iterdir()):
            if (
                path.suffix.lower() == ".m4a"
                and not path.name.startswith(".")
                and not path.stem.lower().endswith(UNFINISHED)
                and not path.is_symlink()
                and path.is_file()
            ):
                yield path, str(path.relative_to(settings.recordings)), engine


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def known_digest(db, path, relative):
    """Hash a file once, then again only when its size or time changes."""
    stat = path.stat()
    row = db.execute(
        "select hash from files where path=? and size=? and mtime=?",
        (relative, stat.st_size, stat.st_mtime_ns),
    ).fetchone()
    if row:
        return row[0]
    key = digest(path)
    with db:
        db.execute(
            "insert or replace into files values(?,?,?,?)",
            (relative, stat.st_size, stat.st_mtime_ns, key),
        )
    return key


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, path)


def this_month():
    return f"{datetime.now():%Y-%m}"


def spent(db, month=None):
    """Add up the money reserved, in one month or in total."""
    if not month:
        return db.execute("select coalesce(sum(cost),0) from jobs").fetchone()[0]
    # Jobs from before months were recorded belong to the month the job was activated.
    return db.execute(
        """select coalesce(sum(cost),0) from jobs where coalesce(json_extract(data,'$.month'),
        (select strftime('%Y-%m',start,'unixepoch','localtime') from activation))=?""",
        (month,),
    ).fetchone()[0]


def record(db, key, cost, state):
    with db:
        db.execute("insert or replace into jobs values(?,?,?)", (key, cost, json.dumps(state)))


def status(db):
    row = db.execute("select start from activation").fetchone()
    jobs = [(json.loads(data), cost) for cost, data in db.execute("select cost,data from jobs")]
    shown = ("path", "stage", "provider", "model", "key", "job", "error")
    return {
        "started": row and datetime.fromtimestamp(row[0]).astimezone().isoformat("T", "seconds"),
        "reserved_inr": spent(db) / 100,
        "reserved_this_month_inr": spent(db, this_month()) / 100,
        "stages": Counter(state["stage"] for state, _ in jobs),
        "jobs": [
            {name: state[name] for name in shown if name in state} | {"reserved_inr": cost / 100}
            for state, cost in jobs
            if state["stage"] != "baseline"
        ],
    }


def activate(db, settings):
    """Start transcribing. Everything already in the library is left alone."""
    if db.execute("select 1 from activation").fetchone():
        return
    for path, relative, _ in inventory(settings):
        key = known_digest(db, path, relative)
        if not db.execute("select 1 from jobs where hash=?", (key,)).fetchone():
            record(db, key, 0, {"stage": "baseline", "path": relative})
    with db:
        db.execute("insert into activation values(?)", (time.time(),))


def process(db, folder, settings, key, state):
    """Move one job as far as it can go, and save each step."""

    def save(**changes):
        state.pop("error", None)
        state.update(changes)
        with db:
            db.execute("update jobs set data=? where hash=?", (json.dumps(state), key))

    provider = state["provider"]
    cleanup = providers.CLEANUP.get(provider, lambda state: None)
    wav = folder / (key + ".wav")
    base = settings.transcripts / state["path"]
    if not base.parent.resolve().is_relative_to(settings.transcripts):
        raise ValueError("unsafe output")
    if state["stage"] == "pending":
        try:
            raw = providers.ADAPTERS[provider](wav, state, save, settings.terms)
        except providers.JobFailed as exc:
            save(stage="failed")
            wav.unlink(missing_ok=True)
            state["error"] = f"JobFailed: {exc}"
            cleanup(state)
            return
        if raw is None:
            return
        document = {"sha256": key, "metadata": state, "raw": raw}
        write(base.with_suffix(".json"), json.dumps(document, ensure_ascii=False))
        save(stage="received")
    wav.unlink(missing_ok=True)
    document = json.loads(base.with_suffix(".json").read_text())
    if document["sha256"] != key:
        raise ValueError("output collision")
    markdown, warning = audio.render(document["raw"], state)
    write(base.with_suffix(".md"), markdown)
    cleanup(state)
    save(stage="review" if warning else "done")


def transcribe(db, folder, settings, filename=None):
    """Resume unfinished jobs, then start one for each new recording."""
    if not db.execute("select 1 from activation").fetchone():
        raise SystemExit("activate first")
    month = this_month()
    budget = settings.monthly_budgets.get(month, settings.budget)
    results = Counter()
    attempted = set()

    def note(relative, result):
        results[result] += 1
        print(f"{relative}: {result}")

    def dispatch(key, state):
        attempted.add(key)
        state.pop("error", None)
        credit_blocked = False
        credit_fallback = False
        try:
            process(db, folder, settings, key, state)
        except Exception as exc:
            state["error"] = f"{type(exc).__name__}: {exc}"[:200]
            credit_fallback = isinstance(exc, providers.CreditFallback)
            credit_blocked = isinstance(exc, providers.OutOfCredit) or (
                state["provider"] == "soniox"
                and isinstance(exc, providers.RequestError)
                and exc.status == 402
            )
        state.pop("intervention", None)
        if state["stage"] == "failed":
            state["intervention"] = "transcription"
        elif credit_blocked or state.get("credit_exhausted"):
            state["intervention"] = "credit"
            state.pop("processing_failures", None)
        elif credit_fallback:
            state["intervention"] = "credit-fallback"
            state.pop("processing_failures", None)
        elif state.get("error"):
            failures = state["processing_failures"] = state.get("processing_failures", 0) + 1
            if failures >= alerts.REPEATED_FAILURES:
                state["intervention"] = "transcription"
        else:
            state.pop("processing_failures", None)
        with db:
            db.execute("update jobs set data=? where hash=?", (json.dumps(state), key))
        note(state["path"], state["stage"])
        if state.get("error"):
            results["errors"] += 1
            print(f"  {state['error']}")

    if not filename:
        for key, data in db.execute("select hash,data from jobs").fetchall():
            state = json.loads(data)
            if state["stage"] in ("pending", "received"):
                dispatch(key, state)

    found = False
    for path, relative, (provider, model) in inventory(settings):
        # Recorders put narrow spaces in names, which nobody types.
        if filename and relative.split() != filename.split():
            continue
        found = True
        stat = path.stat()
        if time.time() - stat.st_mtime < SETTLE_SECONDS or not stat.st_size:
            if filename:
                raise SystemExit("file is empty or still being written")
            continue
        key = known_digest(db, path, relative)
        if key in attempted:
            continue
        row = db.execute("select cost,data from jobs where hash=?", (key,)).fetchone()
        paid, state = (row[0], json.loads(row[1])) if row else (0, {})
        stage = state.get("stage")
        kept = {"path": relative, "month": state.get("month")}  # what was paid stays in its month
        if stage in ("pending", "received", "done", "review"):
            if filename and stage in ("pending", "received"):
                dispatch(key, state)
            elif filename:
                note(relative, "already transcribed")
            continue
        if stage in ("baseline", "invalid", "failed") and not filename:
            continue
        if stage == "held" and spent(db, month) + state["needs"] > budget:
            if state.get("held_month") != month:
                record(db, key, paid, state | {"intervention": "budget", "held_month": month})
            results["held"] += 1
            continue
        if not os.environ.get(providers.KEYS[provider]):
            raise SystemExit(f"missing {providers.KEYS[provider]}")
        output = settings.transcripts / relative
        if (
            output.with_suffix(".md").exists()
            or output.with_suffix(".json").exists()
            or db.execute(
                "select 1 from jobs where cost>0 and hash!=? and json_extract(data,'$.path')=?",
                (key, relative),
            ).fetchone()
        ):
            note(relative, "another recording already used this name")
            results["errors"] += 1
            continue
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            source = Path(tmp) / "source.m4a"
            shutil.copyfile(path, source)
            if digest(source) != key:
                continue  # it changed while being read, so wait for the next run
            wav = Path(tmp) / "audio.wav"
            try:
                info = audio.prepare(source, wav)
            except (
                audio.InvalidAudio,
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
            ) as exc:
                reason = str(exc) if isinstance(exc, audio.InvalidAudio) else "unreadable audio"
                state = kept | {"stage": "invalid", "error": reason}
                if reason != "no speech":
                    state["intervention"] = "broken"
                record(db, key, paid, state)
                note(relative, f"invalid ({reason})")
                continue
            if info["seconds"] > providers.MAX_SECONDS[provider]:
                reason = f"longer than {provider} accepts"
                record(db, key, paid, kept | {
                    "stage": "invalid", "error": reason, "intervention": "broken",
                })
                note(relative, f"invalid ({reason})")
                continue
            cost = math.ceil(info["seconds"] / 60) * providers.RATES[provider]
            if spent(db, month) + cost > budget:
                record(db, key, paid, kept | {
                    "stage": "held", "needs": cost, "intervention": "budget", "held_month": month,
                })
                note(relative, "held")
                continue
            state = dict(
                info, path=relative, provider=provider, model=model, stage="pending", month=month
            )
            wav.replace(folder / (key + ".wav"))
            record(db, key, paid + cost, state)
        dispatch(key, state)
    if filename and not found:
        raise SystemExit("no such recording in a configured folder")
    counts = ", ".join(f"{count} {name}" for name, count in results.items()) or "nothing new"
    print(
        f"{datetime.now().astimezone().isoformat(' ', 'seconds')} {counts}. "
        f"Reserved ₹{spent(db, month) / 100:.2f} of ₹{budget / 100:.2f} for {month}."
    )
    return int(bool(results["errors"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("activate", help="start transcribing and skip every existing recording")
    commands.add_parser("run", help="transcribe new recordings and resume unfinished ones")
    commands.add_parser("status", help="show jobs and the money reserved for them")
    commands.add_parser("file", help="transcribe one recording, old or new").add_argument(
        "filename", help="path inside the recordings folder"
    )
    commands.add_parser("rebuild", help="refresh the local recording catalog")
    library.arguments(commands)
    args = parser.parse_args()
    if args.action in ("list", "search", "show"):
        return library.query(args, Path(os.environ["TRANSCRIPTS_DIR"]))
    folder = Path(os.environ["TRANSCRIPTION_STATE_DIR"]).resolve()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.action == "status":
        print(json.dumps(status(open_db(folder)), indent=2, ensure_ascii=False))
        return 0
    settings = Settings.load()
    with (folder / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another run is active", file=sys.stderr)
            return 75
        db = open_db(folder)
        if args.action == "activate":
            activate(db, settings)
            return 0
        try:
            if args.action != "rebuild":
                return transcribe(db, folder, settings, getattr(args, "filename", None))
        finally:
            try:
                summaries_dir = Path(os.getenv("SUMMARIES_DIR") or settings.recordings / "summaries")
                library.rebuild(db, settings.transcripts, inventory(settings), digest, summaries_dir)
            except Exception as exc:
                raise SystemExit(f"Recording catalog update failed: {exc}") from None
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

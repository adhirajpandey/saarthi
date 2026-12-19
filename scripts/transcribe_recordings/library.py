"""Disposable local recording catalog and passage search."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unicodedata
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from . import summaries
from .audio import clock
from .summaries import LOCAL, readonly

VERSION = 4
SCHEMA = """
create table metadata(signature text);
create table recordings(path text primary key, fingerprint text, source text,
started text, minutes real, office integer, status text, engine text, cost integer,
transcript text, size integer, mtime integer);
create table passages(recording text references recordings(path), time integer, text text);
create index passages_recording on passages(recording);
create table summaries(recording text primary key references recordings(path), title text,
    text text, place text, written_by text, written_on text, out_of_date integer);
create view catalog as
    select r.*, s.title, s.place, s.out_of_date from recordings r
    left join summaries s on s.recording=r.path;
create virtual table search using fts5(text, recording unindexed, time unindexed,
    tokenize="unicode61 categories 'L* N* Co Mn Mc'");
create virtual table vocabulary using fts5vocab(search,'row');
create table spellings(term text primary key, english text);
"""


@contextmanager
def replacement(path):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        with closing(sqlite3.connect(tmp)) as db, db:
            yield db
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def probe(path):
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:format_tags=creation_time",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        timeout=60,
    )
    info = json.loads(result.stdout or b"{}").get("format", {})
    seconds = float(info.get("duration", 0))
    stamp = re.search(r"_W_(\d{8}_\d{6})$", path.stem)
    if stamp:
        end = datetime.strptime(stamp[1], "%Y%m%d_%H%M%S")
        start = end - timedelta(seconds=seconds)
    else:
        created = info.get("tags", {}).get("creation_time")
        end = (
            (
                datetime.fromisoformat(created)
                if created
                else datetime.fromtimestamp(path.stat().st_mtime, LOCAL)
            )
            .astimezone(LOCAL)
            .replace(tzinfo=None)
        )
        name = re.search(
            r"\d+ \w+ at \d+_\d+ [ap]m",
            " ".join(path.stem.split()).replace("Sept", "Sep"),
            re.I,
        )
        start = end - timedelta(seconds=seconds)
        if name:
            possible = []
            for year in range(end.year - 1, end.year + 2):
                try:
                    possible.append(datetime.strptime(f"{year} {name[0]}", "%Y %d %b at %I_%M %p"))
                except ValueError:
                    continue
            if possible:
                start = min(possible, key=lambda t: abs(end - t))
    return start.isoformat(" ", timespec="seconds"), seconds / 60 or None


def passages(body, offset):
    for match in re.finditer(
        r"^\[(\d+):(\d+):(\d+)\]\s*(.*?)(?=^\[\d+:\d+:\d+\]|\Z)", body, re.M | re.S
    ):
        h, m, s = map(int, match.groups()[:3])
        yield offset + h * 3600 + m * 60 + s, match[4].strip()


def add(db, root, item, meta, job, seen):
    relative, fingerprint, size, mtime, started, minutes = item
    cost, data = job
    stage = data.get("stage")
    parts = meta.get("parts", [{"path": str(Path(relative).with_suffix(".md"))}])
    texts = {}
    for part in parts:
        path = Path(part["path"])
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("invalid transcript path")
        if (root / path).is_file():
            texts[str(path)] = ((root / path).read_text(), part.get("offset", 0))
    if not minutes:
        status = "unreadable"
    elif texts:
        review = stage == "review" or any(
            "possible omissions" in body for body, _ in texts.values()
        )
        status = "review" if review else "transcribed"
    elif stage in ("pending", "received", "held"):
        status = "waiting"
    elif stage in ("failed", "invalid"):
        status = "failed"
    else:
        status = "not transcribed"
    start = datetime.fromisoformat(started)
    office = meta.get("office", start.weekday() < 5 and 9 <= start.hour < 20)
    source = "watch" if "_W_" in relative else "phone"
    engine = data.get("provider")
    if texts and not engine:
        engine = next(
            (
                line.split("/")[0]
                for body, _ in texts.values()
                for line in body.splitlines()[:4]
                if line.startswith(("sarvam", "soniox"))
            ),
            None,
        )
    db.execute(
        "insert into recordings values(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            relative,
            fingerprint,
            source,
            started,
            minutes,
            office,
            status,
            engine,
            cost,
            "\n".join(texts) or None,
            size,
            mtime,
        ),
    )
    if texts and fingerprint not in seen:
        seen.add(fingerprint)
        for body, offset in texts.values():
            db.executemany(
                "insert into passages values(?,?,?)",
                ((relative, t, line) for t, line in passages(body, offset)),
            )


def add_summary(db, recording, content):
    try:
        if content is None:
            raise ValueError("unreadable summary")
        # The writer and the prototype read Markdown with universal newlines.
        text = content.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        fields, title, body = summaries.parse_summary(text, recording)
    except ValueError:
        print(f"Skipping broken summary for {recording}", file=sys.stderr)
        return
    lines = summaries.transcript_lines(db, recording)
    db.execute(
        "insert into summaries values(?,?,?,?,?,?,?)",
        (recording, title, body, fields.get("place"), fields["written_by"], fields["written_on"],
         fields["transcript"] != summaries.transcript_hash(lines)),
    )


def rebuild(jobs, root, files, digest, summaries_dir=None):
    root.mkdir(parents=True, exist_ok=True)
    with replacement(root / "jobs-backup.sqlite3") as backup:
        jobs.backup(backup)
    path = root / "recordings.db"
    topics = root / "topics.json"
    metadata = json.loads(topics.read_text()) if topics.exists() else {}
    metadata = {
        name: {key: value for key, value in entry.items() if key in ("office", "parts")}
        for name, entry in metadata.items()
    }
    mapping = root / "spellings.json"
    spellings = json.loads(mapping.read_text()) if mapping.exists() else {}
    records = {
        k: (cost, json.loads(data))
        for k, cost, data in jobs.execute("select hash,cost,data from jobs order by hash")
    }
    hashes = {(p, s, m): k for p, s, m, k in jobs.execute("select * from files")}

    def stamp(p):
        stat = p.stat()
        return stat.st_size, stat.st_mtime_ns

    audio = [(p, (name, *stamp(p))) for p, name, _ in files]
    docs = sorted(
        (str(p.relative_to(root)), *stamp(p))
        for p in root.rglob("*")
        if p.suffix in (".md", ".json") and p.is_file()
    )
    summary_files = {}
    if summaries_dir is not None:
        for _, (recording, _, _) in audio:
            try:
                summary_files[recording] = summaries.summary_path(summaries_dir, recording).read_bytes()
            except FileNotFoundError:
                pass
            except OSError:
                summary_files[recording] = None
    summary_digests = [
        (recording, hashlib.sha256(content).hexdigest() if content is not None else None)
        for recording, content in summary_files.items()
    ]
    signature = hashlib.sha256(
        json.dumps(
            [VERSION, [key for _, key in audio], docs, metadata, spellings, records, summary_digests]
        ).encode()
    ).hexdigest()
    try:
        with closing(readonly(path)) as old:
            cached = {
                (p, s, m): (k, t, d)
                for p, s, m, k, t, d in old.execute(
                    "select path,size,mtime,fingerprint,started,minutes from recordings"
                )
            }
            if old.execute("select signature from metadata").fetchone() == (signature,):
                print("Recordings unchanged")
                return
    except sqlite3.DatabaseError:
        cached = {}
    with replacement(path) as db:
        db.executescript(SCHEMA)
        db.execute("insert into metadata values(?)", (signature,))
        seen = set()
        for p, key in audio:
            name, size, mtime = key
            if key in cached:
                fingerprint, start, minutes = cached[key]
            else:
                fingerprint = hashes.get(key) or digest(p)
                start, minutes = probe(p)
            add(
                db,
                root,
                (name, fingerprint, size, mtime, start, minutes),
                metadata.get(" ".join(name.split()), {}),
                records.get(fingerprint, (None, {})),
                seen,
            )
        db.execute("""update recordings set status='duplicate'
            where transcript is null and fingerprint in
            (select fingerprint from recordings where transcript is not null)""")
        for recording, content in summary_files.items():
            add_summary(db, recording, content)
        db.create_function("normalize", 1, normalize)
        db.execute(
            "insert into search(text,recording,time) select normalize(text),recording,time from passages"
        )
        db.execute(
            "insert into search(text,recording) select normalize(text),recording from summaries"
        )
        if not all(re.fullmatch("[a-z]+", v) for v in spellings.values()):
            raise ValueError("expected lowercase English words in spellings.json")
        db.executemany(
            "insert into spellings values(?,?)",
            {normalize(k): v for k, v in spellings.items()}.items(),
        )
    print(f"Indexed {len(audio)} recordings")


def normalize(text):
    return unicodedata.normalize("NFC", text)


def plural(word):
    if re.search(r"[^aeiou]y$", word):
        return word[:-1] + "ies"
    return word + ("es" if word.endswith(("s", "x", "z", "ch", "sh")) else "s")


def alternatives(db, word):
    aliases = dict(db.execute("select term,english from spellings"))
    base = aliases.get(word, word)
    if base in {"new", "news"} or not re.fullmatch("[a-z]{3,}", base):
        forms = {base}
    else:
        forms = {base, plural(base)}
        for candidate in (base[:-1], base[:-2], base[:-3] + "y"):
            if len(candidate) >= 3 and plural(candidate) == base:
                forms.add(candidate)
    terms = {k for k, v in aliases.items() if v in forms}
    for form in forms:
        if db.execute("select 1 from vocabulary where term=?", (form,)).fetchone():
            terms.add(form)
    return sorted(terms - {word})


def excerpt(line, full):
    words = line.split()
    if not full:
        match = next(i for i, w in enumerate(words) if chr(1) in w)
        start = max(0, min(match - 12, len(words) - 25))
        end = min(start + 25, len(words))
        # Long words can make even a short excerpt hard to scan.
        while end - start > 1 and len(" ".join(words[start:end])) > 160:
            if match - start >= end - match:
                start += 1
            else:
                end -= 1
        words = (["…"] if start else []) + words[start:end] + (["…"] if end < len(words) else [])
    return " ".join(words).replace(chr(1), "").replace(chr(2), "")


def arguments(commands):
    for name in ("list", "search"):
        parser = commands.add_parser(name)
        if name == "search":
            parser.add_argument("--full", action="store_true")
            parser.add_argument("words", nargs="+")
        parser.add_argument("--from", dest="since", type=date.fromisoformat)
        parser.add_argument("--to", type=date.fromisoformat)
        parser.add_argument("--source", choices=("phone", "watch"))
        parser.add_argument("--office", action="store_true")
        parser.add_argument("--place", help="use summaries with this place")
        parser.add_argument("--min-minutes", type=float)
        parser.add_argument("--all", action="store_true")
    commands.add_parser("show", help="print a recording summary").add_argument("path")


def query(args, root):
    with closing(readonly(root / "recordings.db")) as db:
        db.row_factory = sqlite3.Row
        if args.action == "show":
            row = db.execute(
                "select text,out_of_date from summaries where recording=?", (args.path,)
            ).fetchone()
            if row is None:
                print("No summary for that recording.", file=sys.stderr)
                return 1
            if row["out_of_date"]:
                print("[out of date]\n")
            print(row["text"], end="" if row["text"].endswith("\n") else "\n")
            return 0
        conditions = {
            "date(started)>=?": args.since,
            "date(started)<=?": args.to,
            "source=?": args.source,
            "office=?": args.office or None,
            "place=? collate nocase": args.place,
            "minutes>=?": args.min_minutes,
        }
        filters = [
            (k, str(v) if isinstance(v, date) else v)
            for k, v in conditions.items()
            if v is not None
        ]
        where = " and ".join(k for k, _ in filters) or "1"
        params = [v for _, v in filters]
        scope = where if args.all else where + " and status in ('transcribed','review')"

        def summary(row):
            length = f"{row['minutes']:.1f} min" if row["minutes"] else "? min"
            title = row["title"] or row["path"]
            if args.action == "search" and not args.full:
                title = textwrap.shorten(title, width=68, placeholder="…")
            stale = " [out of date]" if row["out_of_date"] else ""
            return f"{row['started']} {row['source']} {length} · {title}{stale}"

        if args.action == "list":
            for row in db.execute(
                f"select * from catalog where {scope} order by started", params
            ):
                print(summary(row), row["status"])
            return 0
        words = re.findall(r"[a-z0-9\u0900-\u0963]+", normalize(" ".join(args.words).lower()))
        if not words:
            raise SystemExit("Enter a search word")
        groups = [[w, *alternatives(db, w)] for w in words]
        hits = set()
        results = {}
        sql = f"""select r.*,search.rowid as id,search.time,
            highlight(search,0,char(1),char(2)) as line
            from search join catalog r on r.path=search.recording
            where search match ? and {scope} order by started,search.time"""
        for expanded in (False, True):
            if expanded and all(len(g) == 1 for g in groups):
                break
            expr = " AND ".join(
                "(" + " OR ".join('"' + term + '"' for term in (g if expanded else g[:1])) + ")"
                for g in groups
            )
            for row in db.execute(sql, [expr, *params]):
                if row["id"] in hits:
                    continue
                hits.add(row["id"])
                line = row["line"]
                matched = sorted(set(re.findall("\x01(.*?)\x02", line.lower())) - set(words))
                label = f" [{', '.join(matched)}]" if expanded else ""
                results.setdefault(row["path"], []).append((row, label))
        groups = list(results.values())
        if args.full:
            groups.sort(key=lambda rows: rows[0][0]["started"])
        else:
            groups.sort(key=len, reverse=True)
        for rows in groups if args.full else groups[:10]:
            count = len(rows)
            print(summary(rows[0][0]), f"· {count} match" + ("es" if count != 1 else ""))
            rows.sort(key=lambda hit: hit[0]["time"] is not None)
            for row, label in rows if args.full else rows[:3]:
                source = "summary" if row["time"] is None else clock(row["time"])
                print("  " + source + label, excerpt(row["line"], args.full))
            if not args.full and len(rows) > 3:
                print(f"  {len(rows) - 3} more passages not shown")
        if not args.full and len(groups) > 10:
            print(
                f"{len(groups) - 10} more recordings not shown "
                f"({sum(map(len, groups[10:]))} passages)"
            )
        if not hits:
            count = db.execute(
                f"select count(*) from catalog where {where} and transcript is null "
                "and status!='duplicate'",
                params,
            ).fetchone()[0]
            print(f"No matches. {count} recordings in range have no transcript.")
        return 0

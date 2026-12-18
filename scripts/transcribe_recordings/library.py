"""Disposable local recording catalog and passage search."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import unicodedata
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path

from .audio import clock

VERSION = 2
LOCAL = timezone(timedelta(hours=5, minutes=30))
SCHEMA = """
create table metadata(signature text);
create table recordings(path text primary key, fingerprint text, source text,
started text, minutes real, office integer, status text, engine text, cost integer,
transcript text, topic text, size integer, mtime integer);
create table passages(recording text references recordings(path), time integer, text text);
create virtual table search using fts5(text, content='passages',
    tokenize="unicode61 categories 'L* N* Co Mn Mc'");
create virtual table vocabulary using fts5vocab(search,'row');
create table spellings(sound text, term text, primary key(sound,term));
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


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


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
                    possible.append(
                        datetime.strptime(f"{year} {name[0]}", "%Y %d %b at %I_%M %p")
                    )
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
        "insert into recordings values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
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
            meta.get("topic"),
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


def rebuild(jobs, root, files, digest):
    root.mkdir(parents=True, exist_ok=True)
    with replacement(root / "jobs-backup.sqlite3") as backup:
        jobs.backup(backup)
    path = root / "recordings.db"
    topics = root / "topics.json"
    metadata = json.loads(topics.read_text()) if topics.exists() else {}
    records = {
        k: (cost, json.loads(data))
        for k, cost, data in jobs.execute(
            "select hash,cost,data from jobs order by hash"
        )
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
    signature = hashlib.sha256(
        json.dumps(
            [VERSION, [key for _, key in audio], docs, metadata, records]
        ).encode()
    ).hexdigest()
    cached = {}
    if path.exists():
        with closing(readonly(path)) as old:
            if old.execute("select signature from metadata").fetchone() == (signature,):
                print("Recordings unchanged")
                return
            cached = {
                (p, s, m): (k, t, d)
                for p, s, m, k, t, d in old.execute(
                    "select path,size,mtime,fingerprint,started,minutes from recordings"
                )
            }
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
        db.execute("insert into search(search) values('rebuild')")
        db.executemany(
            "insert into spellings values(?,?)",
            ((sound(w), w) for (w,) in db.execute("select term from vocabulary")),
        )
    print(f"Indexed {len(audio)} recordings")


C = dict(
    zip(
        "कखगघङचछजझञटठडढणतथदधनपफबभमयरलवशषसह",
        "k kh g gh n ch ch j jh n t th d dh n t th d dh n p f b bh m y r l v sh sh s h".split(),
    )
)
V = {
    "ा": "a",
    "ि": "i",
    "ी": "i",
    "ु": "u",
    "ू": "u",
    "ृ": "ri",
    "े": "e",
    "ै": "ai",
    "ो": "o",
    "ौ": "au",
    "ॉ": "o",
    "ॅ": "e",
    "ं": "n",
    "ँ": "n",
    "ः": "",
}
I = {
    "अ": "a",
    "आ": "a",
    "इ": "i",
    "ई": "i",
    "उ": "u",
    "ऊ": "u",
    "ऋ": "ri",
    "ए": "e",
    "ऐ": "ai",
    "ओ": "o",
    "औ": "au",
    "ऑ": "o",
    "ऍ": "e",
}


def latin(w):
    w = (
        unicodedata.normalize("NFD", w)
        .replace("फ़", "f")
        .replace("ज़", "z")
        .replace("़", "")
    )
    return "".join(C.get(c, V.get(c, I.get(c, "" if c == "्" else c))) for c in w)


def sound(w):
    w = latin(w.lower()).replace("ow", "o").replace("iew", "iyu")
    for a, b in (
        ("tion", "shn"),
        ("sion", "shn"),
        ("ck", "k"),
        ("ph", "f"),
        ("ch", "C"),
        ("sh", "S"),
        ("th", "t"),
        ("dh", "d"),
        ("bh", "b"),
        ("gh", "g"),
        ("kh", "k"),
        ("jh", "j"),
        ("ce", "se"),
        ("ci", "si"),
        ("cy", "si"),
        ("ge", "je"),
        ("gi", "ji"),
        ("x", "ks"),
        ("q", "k"),
        ("c", "k"),
        ("w", "v"),
        ("z", "j"),
    ):
        w = w.replace(a, b)
    first = w[:1] if w[:1] not in "aeiou" else "a"
    w = first + re.sub("[aeiouyh]", "", w[1:])
    return re.sub(r"(.)\1+", r"\1", w)


def spelling(word):
    w = latin(word.replace("ै", "a").replace("ाइ", "i"))
    for old, new in (
        ("tion", "shn"),
        ("sion", "shn"),
        ("iew", "iyu"),
        ("ow", "o"),
        ("w", "v"),
        ("ck", "k"),
        ("ce", "s"),
        ("ge", "je"),
        ("c", "k"),
        ("ee", "i"),
        ("ay", "e"),
        ("base", "bes"),
        ("line", "lin"),
    ):
        w = w.replace(old, new)
    return w.removesuffix("e")


def close_spelling(a, b):
    # Keep repeated consonants and the stressed vowel before -tion.
    if re.sub("[aeiouyh]", "", a) != re.sub("[aeiouyh]", "", b):
        return False
    if a.endswith("shn") and a[-4:-3] != b[-4:-3]:
        return False
    if a.endswith("i") != b.endswith("i"):
        return False
    return SequenceMatcher(None, *sorted((a, b))).ratio() >= 0.72


def alternatives(db, word):
    if len(word) < 3 or not (word.isascii() or re.fullmatch("[\u0900-\u0963]+", word)):
        return []
    match = spelling(word)
    return [
        term
        for (term,) in db.execute(
            "select term from spellings where sound=?", (sound(word),)
        )
        if word.isascii() != term.isascii() and close_spelling(match, spelling(term))
    ]


def arguments(commands):
    for name in ("list", "search"):
        parser = commands.add_parser(name)
        if name == "search":
            parser.add_argument("words", nargs="+")
        parser.add_argument("--from", dest="since", type=date.fromisoformat)
        parser.add_argument("--to", type=date.fromisoformat)
        parser.add_argument("--source", choices=("phone", "watch"))
        parser.add_argument("--office", action="store_true")
        parser.add_argument("--min-minutes", type=float)
        parser.add_argument("--all", action="store_true")


def query(args, root):
    with closing(readonly(root / "recordings.db")) as db:
        db.row_factory = sqlite3.Row
        conditions = {
            "date(started)>=?": args.since,
            "date(started)<=?": args.to,
            "source=?": args.source,
            "office=?": args.office or None,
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
            return f"{row['started']} {row['source']} {length} · {row['topic'] or row['path']}"

        if args.action == "list":
            for row in db.execute(
                f"select * from recordings where {scope} order by started", params
            ):
                print(summary(row), row["status"])
            return 0
        words = re.findall(r"[a-z0-9\u0900-\u0963]+", " ".join(args.words).lower())
        if not words:
            raise SystemExit("Enter a search word")
        groups = [[w, *alternatives(db, w)] for w in words]
        hits = set()
        sql = f"""select r.*,p.rowid as id,p.time,highlight(search,0,char(1),char(2)) as line
            from search join passages p on search.rowid=p.rowid join recordings r on r.path=p.recording
            where search match ? and {scope} order by started,p.time"""
        for expanded in (False, True):
            if expanded and all(len(g) == 1 for g in groups):
                break
            expr = " AND ".join(
                "("
                + " OR ".join('"' + term + '"' for term in (g if expanded else g[:1]))
                + ")"
                for g in groups
            )
            for row in db.execute(sql, [expr, *params]):
                if row["id"] in hits:
                    continue
                hits.add(row["id"])
                line = row["line"]
                matched = sorted(
                    set(re.findall("\x01(.*?)\x02", line.lower())) - set(words)
                )
                label = f" [sounds like: {', '.join(matched)}]" if expanded else ""
                print(
                    summary(row),
                    clock(row["time"]) + label,
                    " ".join(line.replace("\x01", "").replace("\x02", "").split()),
                )
        if not hits:
            count = db.execute(
                f"select count(*) from recordings where {where} and transcript is null",
                params,
            ).fetchone()[0]
            print(f"No matches. {count} recordings in range have no transcript.")
        return 0

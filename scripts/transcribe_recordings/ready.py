"""Announce newly processed recordings in one private message."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

LISTED = 10
SOURCES = {"phone": "Pixel", "watch": "Watch"}


def read_only(path: Path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def processed(index: Path):
    with closing(read_only(index)) as db:
        db.row_factory = sqlite3.Row
        return db.execute("""
            select fingerprint, source, started, minutes, title,
                exists(select 1 from passages p where p.recording=c.path and trim(p.text)<>'') as speech
            from catalog c
            where status in ('transcribed','review') and fingerprint is not null
            order by started, path
        """).fetchall()


def details(row, today: date):
    started = datetime.fromisoformat(row["started"])
    when = f"{started:%I:%M} {'am' if started.hour < 12 else 'pm'}".lstrip("0")
    if started.date() != today:
        when = f"{started.day} {started:%b}, {when}"
    minutes = round(row["minutes"])
    hours, rest = divmod(minutes, 60)
    length = f"{hours} h {rest} min" if hours else f"{minutes} min" if minutes else "under 1 min"
    return f"{when} · {length} · {SOURCES.get(row['source'], row['source'])}"


def message_for(rows, summary_failed: bool, today: date):
    pending = [row for row in rows if row["speech"] and not row["title"]]
    if len(rows) > 1:
        heading = f"{len(rows)} recordings ready"
    else:
        heading = "Recording ready, summary pending" if pending else "Recording ready"
    blocks = []
    for row in rows[-LISTED:]:
        if row["title"]:
            note = row["title"]
        elif not row["speech"]:
            note = "No speech found."
        elif summary_failed:
            note = "The transcript is ready to use. The summary will be retried within 2 hours."
        else:
            note = "The transcript is ready to use. It has no summary."
        blocks.append(f"{details(row, today)}\n{note}")
    if len(rows) > LISTED:
        blocks.append(f"And {len(rows) - LISTED} older ones.")
    return f"*{heading}*\n" + ("\n" if len(rows) > 1 else "") + "\n\n".join(blocks)


def announce(state: Path, index: Path, settings, summary_failed=False, summaries_waiting=False, dry_run=False):
    """Send each recording once. The first run only notes what is already there."""
    from shared.notifications.notify import notify

    rows = processed(index)
    if dry_run and not state.exists():
        print(f"First run: would note {len(rows)} existing recordings without announcing them.")
        return 0
    with closing(read_only(state) if dry_run else sqlite3.connect(state)) as db:
        started = db.execute("select 1 from sqlite_master where name='announced'").fetchone()
        if not started:
            if dry_run:
                print(f"First run: would note {len(rows)} existing recordings without announcing them.")
                return 0
            with db:
                db.execute("create table announced(fingerprint text primary key)")
                db.executemany("insert or ignore into announced values(?)", [(row["fingerprint"],) for row in rows])
            print(f"Noted {len(rows)} existing recordings. New ones will be announced.")
            return 0
        known = {key for key, in db.execute("select fingerprint from announced")}
        # Another summary pass follows shortly, so let it add the missing titles.
        new = [
            row for row in rows if row["fingerprint"] not in known
            and not (summaries_waiting and row["speech"] and not row["title"])
        ]
        if dry_run:
            print(message_for(new, summary_failed, date.today()) if new else "No new recordings to announce.")
            return 0
        if not new:
            return 0
        # An unconfirmed send may still have arrived, so it is never repeated.
        fingerprints = [(row["fingerprint"],) for row in new]
        with db:
            db.executemany("insert or ignore into announced values(?)", fingerprints)
        delivery = notify(message_for(new, summary_failed, date.today()), settings)
        if delivery.status == "failed":
            # It certainly didn't arrive, so the next run can announce it.
            with db:
                db.executemany("delete from announced where fingerprint=?", fingerprints)
        return int(not delivery.accepted)

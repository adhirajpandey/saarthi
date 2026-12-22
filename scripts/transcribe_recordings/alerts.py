"""Send private WhatsApp messages about recordings: problems, then new ones that are ready."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
from collections.abc import Mapping
from contextlib import closing, nullcontext
from datetime import datetime
from pathlib import Path

from . import ready

REPEATED_FAILURES = 3
STATE_DB = "alerts.sqlite3"
PROVIDERS = {"soniox": "Soniox", "sarvam": "Sarvam"}
MESSAGES = {
    "budget": "This month's transcription budget is used up, so recordings are waiting. Raise the cap if you need them now.",
    "broken": "Some recordings could not be read. Check their status and sync them again.",
    "transcription": "Transcription has failed. Check the transcription log.",
    "summary": "Summaries have failed 3 times in a row. Check the summary log.",
    "summary-account": "The summary account is out of quota or signed out. Check its login.",
    "sync-stale": "No sync from the Pixel in over 27 hours. Check that it's online, then tap the sync button.",
    "watch-incomplete": "Some watch recordings are incomplete on the phone. Keep the watch and phone close until they finish.",
}


def read_only(path: Path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def open_state(folder: Path, dry_run: bool = False):
    path = folder / STATE_DB
    if dry_run and path.exists():
        return read_only(path)
    db = sqlite3.connect(":memory:" if dry_run else path)
    db.executescript("""
        create table if not exists attempted(kind text, scope text, primary key(kind, scope));
        create table if not exists stages(stage text primary key, failures integer not null);
    """)
    return db


def record_stage(db, stage: str, failures: int):
    db.execute(
        "insert into stages values(?, ?) on conflict(stage) do update set failures=excluded.failures",
        (stage, failures),
    )


def record_summary_account(folder: Path, unavailable: bool):
    with closing(open_state(folder)) as db, db:
        record_stage(db, "summary-account", int(unavailable))


def job_issues(folder: Path, month: str):
    path = folder / "jobs.sqlite3"
    if not path.exists():
        return set()
    issues = set()
    with closing(read_only(path)) as db:
        for key, data in db.execute("select hash,data from jobs"):
            job = json.loads(data)
            observed = job.get("intervention")
            if observed == "budget" and job["stage"] == "held" and job.get("held_month") == month:
                issues.add(("budget", month))
            elif observed == "broken" and job["stage"] == "invalid":
                issues.add(("broken", key))
            elif observed == "credit" and job["stage"] == "pending" and job.get("provider") in PROVIDERS:
                issues.add(("credit", job["provider"]))
            elif observed == "credit-fallback" and job["stage"] == "pending":
                issues.add(("credit-fallback", "sarvam"))
            elif observed == "transcription" and job["stage"] in ("pending", "received", "failed"):
                issues.add(("transcription", key))
    return issues


def pending_issues(
    db, issues, exit_codes: Mapping[str, int | None],
    sync_checks: Mapping[str, int | None], dry_run: bool,
):
    stages = dict(db.execute("select stage,failures from stages"))
    if exit_codes.get("summary") == 0:
        stages["summary-account"] = 0
        if not dry_run:
            record_stage(db, "summary-account", 0)
    has_credit = any(kind == "credit" for kind, _ in issues)
    # A refused key with alternatives remaining is part of normal recovery.
    fallback = ("credit-fallback", "sarvam") in issues
    issues.discard(("credit-fallback", "sarvam"))
    if stages.get("summary-account"):
        issues.add(("summary-account", "account"))
    for stage, code in exit_codes.items():
        count = stages.get(stage, 0)
        has_account_issue = (has_credit or fallback) if stage == "transcription" else stages.get("summary-account")
        if code is not None and code != 75:
            count = count + 1 if code and not has_account_issue else 0
            if not dry_run:
                record_stage(db, stage, count)
        if count >= REPEATED_FAILURES and not has_account_issue:
            issues.add((stage, "run"))
    for kind, status in sync_checks.items():
        if status is None:
            status = stages.get(kind, 0)
        elif not dry_run:
            record_stage(db, kind, status)
        if status:
            issues.add((kind, "sync"))
    attempted = set(db.execute("select kind,scope from attempted"))
    if not dry_run:
        db.executemany(
            "delete from attempted where kind=? and scope=?",
            [(kind, scope) for kind, scope in attempted - issues if kind != "budget"],
        )
    return issues - attempted


def message_for(issues):
    kinds = {kind for kind, _ in issues}
    messages = [message for kind, message in MESSAGES.items() if kind in kinds]
    for provider, label in PROVIDERS.items():
        if ("credit", provider) in issues:
            messages.append(f"{label} is out of credit. Top it up or check its limits.")
    return "*Recordings need attention*\n" + "\n\n".join(messages)


def run(folder, settings, exit_codes, sync_checks, dry_run=False):
    from shared.notifications.whatsapp import send_whatsapp_message, whatsapp_available

    # Serialize senders, without holding a SQLite write transaction over the socket.
    lock_context = nullcontext() if dry_run else (folder / "alerts.lock").open("a")
    with lock_context as lock:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        issues = job_issues(folder, f"{datetime.now():%Y-%m}")
        with closing(open_state(folder, dry_run)) as db:
            with db:
                pending = pending_issues(db, issues, exit_codes, sync_checks, dry_run)
            if dry_run:
                print(message_for(pending) if pending else "No new recording alerts.")
                return 0
            if not pending:
                return 0
            if not whatsapp_available(settings.socket_path):
                print("Recording alerts are waiting for the WhatsApp socket.")
                return 1
            # Once a request begins, lack of an acknowledgment can still mean acceptance.
            with db:
                db.executemany("insert into attempted values(?, ?)", sorted(pending))
            return int(not send_whatsapp_message(message_for(pending), settings))


def main():
    from shared.settings import get_recording_alert_whatsapp_settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transcription-exit", type=int, help="exit status of the scheduled transcription")
    parser.add_argument("--summary-exit", type=int, help="exit status of the scheduled summary")
    parser.add_argument("--summaries-waiting", action="store_true", help="hold recordings without a summary for the next summary pass")
    parser.add_argument("--sync-stale", type=int, choices=(0, 1), help="whether the latest phone sync is stale")
    parser.add_argument("--watch-incomplete", type=int, choices=(0, 1), help="whether watch transfers are still incomplete")
    parser.add_argument("--dry-run", action="store_true", help="preview new messages without writing state or sending")
    args = parser.parse_args()
    try:
        settings = get_recording_alert_whatsapp_settings()
    except (TypeError, ValueError):
        parser.exit(1, "Invalid WhatsApp configuration for recording alerts.\n")
    if settings is None:
        print("Recording WhatsApp alerts are disabled.")
        return 0
    try:
        folder = Path(os.environ["TRANSCRIPTION_STATE_DIR"]).resolve(strict=True)
        failed = run(
            folder, settings, {"transcription": args.transcription_exit, "summary": args.summary_exit},
            {"sync-stale": args.sync_stale, "watch-incomplete": args.watch_incomplete},
            dry_run=args.dry_run,
        )
        transcripts = os.getenv("TRANSCRIPTS_DIR")
        if transcripts and (args.dry_run or args.summary_exit not in (None, 75)):
            failed = ready.announce(
                folder / STATE_DB, Path(transcripts) / "recordings.db", settings,
                summary_failed=bool(args.summary_exit), summaries_waiting=args.summaries_waiting,
                dry_run=args.dry_run,
            ) or failed
        return failed
    except (KeyError, OSError, sqlite3.Error, ValueError):
        parser.exit(1, "Could not read or update recording message state.\n")


if __name__ == "__main__":
    raise SystemExit(main())

"""Send private messages about recordings: problems, then new ones that are ready."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
from collections.abc import Mapping
from contextlib import closing, contextmanager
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
    db = sqlite3.connect(":memory:" if dry_run else path)
    if dry_run and path.exists():
        with closing(read_only(path)) as saved:
            saved.backup(db)
    with db:
        db.execute("begin immediate")
        tables = {name for name, in db.execute("select name from sqlite_master where type='table'")}
        if "stages" not in tables:
            db.execute("create table stages(stage text primary key, failures integer not null)")
        if "alerts" not in tables:
            db.execute("""
                create table alerts(kind text, scope text, status text not null, channel text,
                    primary key(kind, scope))
            """)
            if "attempted" in tables:
                # The old table noted each attempt, but not whether it arrived.
                db.execute("insert into alerts select kind,scope,'unknown',null from attempted")
    return db


def record_stage(db, stage: str, failures: int):
    db.execute(
        "insert into stages values(?, ?) on conflict(stage) do update set failures=excluded.failures",
        (stage, failures),
    )


def record_alerts(db, issues, status: str, channel: str | None = None):
    db.executemany(
        """insert into alerts values(?, ?, ?, ?) on conflict(kind, scope)
        do update set status=excluded.status, channel=excluded.channel""",
        [(kind, scope, status, channel) for kind, scope in sorted(issues)],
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
    """Map each issue that no channel has accepted to its last status, or None if it's new."""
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
    statuses = {
        (kind, scope): status for kind, scope, status in db.execute("select kind,scope,status from alerts")
    }
    if not dry_run:
        db.executemany(
            "delete from alerts where kind=? and scope=?",
            [(kind, scope) for kind, scope in statuses.keys() - issues if kind != "budget"],
        )
    return {issue: statuses.get(issue) for issue in issues if statuses.get(issue) != "accepted"}


def message_for(issues):
    kinds = {kind for kind, _ in issues}
    messages = [message for kind, message in MESSAGES.items() if kind in kinds]
    for provider, label in PROVIDERS.items():
        if ("credit", provider) in issues:
            messages.append(f"{label} is out of credit. Top it up or check its limits.")
    return "*Recordings need attention*\n" + "\n\n".join(messages)


@contextmanager
def sender_lock(folder, dry_run):
    """Let one job send at a time, without holding a SQLite write transaction over a send."""
    if dry_run:
        yield
        return
    with (folder / "alerts.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def run(folder, settings, exit_codes, sync_checks, dry_run=False):
    from shared.notifications.notify import notify

    issues = job_issues(folder, f"{datetime.now():%Y-%m}")
    with closing(open_state(folder, dry_run)) as db:
        with db:
            pending = pending_issues(db, issues, exit_codes, sync_checks, dry_run)
        if dry_run:
            print(message_for(pending) if pending else "No new recording alerts.")
            return 0
        if not pending:
            return 0
        # An unknown alert may already be on WhatsApp, so only email repeats it.
        unknown = {issue for issue, status in pending.items() if status == "unknown"}
        failed = False
        for batch, email_only in ((pending.keys() - unknown, False), (unknown, True)):
            if not batch:
                continue
            # If this job dies during the send, the next run finds it unknown.
            with db:
                record_alerts(db, batch, "unknown")
            delivery = notify(message_for(batch), settings, email_only=email_only)
            with db:
                record_alerts(db, batch, str(delivery.status), delivery.channel)
            if not delivery.accepted:
                print("Recording alerts were not delivered.")
                failed = True
        return int(failed)


def main():
    from shared.settings import get_recording_alert_settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transcription-exit", type=int, help="exit status of the scheduled transcription")
    parser.add_argument("--summary-exit", type=int, help="exit status of the scheduled summary")
    parser.add_argument("--summaries-waiting", action="store_true", help="hold recordings without a summary for the next summary pass")
    parser.add_argument("--sync-stale", type=int, choices=(0, 1), help="whether the latest phone sync is stale")
    parser.add_argument("--watch-incomplete", type=int, choices=(0, 1), help="whether watch transfers are still incomplete")
    parser.add_argument("--dry-run", action="store_true", help="preview new messages without writing state or sending")
    args = parser.parse_args()
    try:
        settings = get_recording_alert_settings()
    except (TypeError, ValueError):
        parser.exit(1, "Invalid notification configuration for recording alerts.\n")
    if settings is None:
        print("Recording WhatsApp alerts are disabled.")
        return 0
    try:
        folder = Path(os.environ["TRANSCRIPTION_STATE_DIR"]).resolve(strict=True)
        with sender_lock(folder, args.dry_run):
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

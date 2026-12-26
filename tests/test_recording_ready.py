import fcntl
import sqlite3
from datetime import date

import pytest

from scripts.transcribe_recordings import ready
from shared.notifications.whatsapp import SendStatus
from tests.test_recording_alerts import alert_cli  # noqa: F401


@pytest.fixture
def library(tmp_path, monkeypatch, alert_cli):  # noqa: F811
    folder = tmp_path / "transcripts"
    folder.mkdir()
    monkeypatch.setenv("TRANSCRIPTS_DIR", str(folder))
    with sqlite3.connect(folder / "recordings.db") as db:
        db.executescript("""
            create table recordings(path text primary key, fingerprint text, source text,
                started text, minutes real, status text);
            create table passages(recording text, time integer, text text);
            create table summaries(recording text primary key, title text);
            create view catalog as select r.*, s.title from recordings r
                left join summaries s on s.recording=r.path;
        """)

    def add(path, title=None, started="2026-12-21 17:46:00", minutes=30.05, source="phone",
            status="transcribed", text="hello", fingerprint=None):
        with sqlite3.connect(folder / "recordings.db") as db:
            db.execute("insert or replace into recordings values(?,?,?,?,?,?)",
                       (path, fingerprint or f"hash-{path}", source, started, minutes, status))
            db.execute("insert into passages values(?,0,?)", (path, text))
            if title:
                db.execute("insert or replace into summaries values(?,?)", (path, title))

    cli, send, mail = alert_cli
    return add, cli, send, mail


def start(cli, send):
    assert cli("--summary-exit", "0") == 0
    send.assert_not_called()


def test_first_run_is_quiet_then_each_recording_is_sent_once(library):
    add, cli, send, _ = library
    add("old", "Old talk")
    start(cli, send)
    add("new", "Titan talk")
    assert cli("--transcription-exit", "0") == 0
    send.assert_not_called()
    assert cli("--summary-exit", "0") == cli("--summary-exit", "0") == 0
    send.assert_called_once()
    assert send.call_args.args[0] == "*Recording ready*\n21 Dec, 5:46 pm · 30 min · Pixel\nTitan talk"
    add("renamed", "Titan talk", fingerprint="hash-new")
    assert cli("--summary-exit", "0") == 0
    send.assert_called_once()


def test_recordings_that_finish_together_share_a_message(library):
    add, cli, send, _ = library
    start(cli, send)
    add("b", "Second", started="2026-12-21 17:46:00")
    add("a", "First", started="2026-12-21 00:05:00", minutes=78.7, source="watch", status="review")
    add("c", status="not transcribed", started="2026-12-21 18:00:00")
    add("d", started="2026-12-21 19:00:00", minutes=0.2, text=" ")
    assert cli("--summary-exit", "0") == 0
    send.assert_called_once()
    assert send.call_args.args[0] == (
        "*3 recordings ready*\n\n21 Dec, 12:05 am · 1 h 19 min · Watch\nFirst\n\n"
        "21 Dec, 5:46 pm · 30 min · Pixel\nSecond\n\n"
        "21 Dec, 7:00 pm · under 1 min · Pixel\nNo speech found."
    )


def test_failed_summary_is_announced_once(library):
    add, cli, send, _ = library
    start(cli, send)
    add("new")
    assert cli("--summary-exit", "1") == 0
    message = send.call_args.args[0]
    assert message.startswith("*Recording ready, summary pending*\n")
    assert "retried within 2 hours" in message
    add("new", "Late title")
    assert cli("--summary-exit", "0") == 0
    send.assert_called_once()


def test_recording_that_arrived_during_a_summary_run_waits_for_its_title(library):
    add, cli, send, _ = library
    start(cli, send)
    add("first", "First")
    add("second")
    assert cli("--summary-exit", "0", "--summaries-waiting") == 0
    assert "First" in send.call_args.args[0] and "ready*" in send.call_args.args[0]
    assert "transcript" not in send.call_args.args[0]
    add("second", "Second")
    assert cli("--summary-exit", "0") == 0
    assert send.call_count == 2
    assert "Second" in send.call_args.args[0] and "First" not in send.call_args.args[0]


def test_email_fallback_counts_as_announced(library):
    add, cli, send, mail = library
    start(cli, send)
    add("new", "Title")
    send.return_value = SendStatus.FAILED
    assert cli("--summary-exit", "0") == cli("--summary-exit", "0") == 0
    send.assert_called_once()
    mail.assert_called_once()
    assert mail.call_args.kwargs["subject"] == "Recording ready"


def test_outage_of_both_channels_waits_and_unconfirmed_send_is_not_repeated(library):
    add, cli, send, mail = library
    start(cli, send)
    add("new", "Title")
    mail.return_value = False
    send.return_value = SendStatus.FAILED
    assert cli("--summary-exit", "0") == cli("--summary-exit", "0") == 1
    assert send.call_count == 2
    send.return_value = SendStatus.UNKNOWN
    assert cli("--summary-exit", "0") == 1
    assert cli("--summary-exit", "0") == 0
    assert send.call_count == 3


def test_no_other_job_can_send_during_an_announcement(library, tmp_path):
    add, cli, send, _ = library
    start(cli, send)
    add("new", "Title")

    def second_job(*_args):
        with (tmp_path / "alerts.lock").open("a") as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return SendStatus.ACCEPTED

    send.side_effect = second_job
    assert cli("--summary-exit", "0") == 0
    send.assert_called_once()


def test_dry_run_changes_nothing(library, tmp_path, capsys):
    add, cli, send, _ = library
    add("old", "Old")
    assert cli("--dry-run") == 0
    assert "would note 1 existing" in capsys.readouterr().out
    assert not (tmp_path / "alerts.sqlite3").exists()
    start(cli, send)
    add("new", "Title")
    assert cli("--dry-run") == 0
    assert "*Recording ready*" in capsys.readouterr().out
    send.assert_not_called()
    assert cli("--summary-exit", "0") == 0
    send.assert_called_once()


def test_missing_index_does_not_mark_anything(library, tmp_path):
    add, cli, send, _ = library
    index = tmp_path / "transcripts/recordings.db"
    index.rename(index.with_suffix(".bak"))
    with pytest.raises(SystemExit):
        cli("--summary-exit", "0")
    index.with_suffix(".bak").rename(index)
    add("old", "Old")
    start(cli, send)


def test_long_batches_are_cut_and_today_has_no_date():
    row = {"source": "phone", "started": "2026-12-22 09:05:00", "minutes": 5, "title": "T", "speech": 1}
    message = ready.message_for([row] * 12, False, date(2026, 12, 22))
    assert message.count("\nT") == 10
    assert "9:05 am · 5 min" in message and "22 Dec" not in message
    assert message.endswith("And 2 older ones.")

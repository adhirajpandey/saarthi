import json
import sqlite3
from datetime import datetime
from unittest.mock import Mock

import pytest

from scripts.transcribe_recordings import alerts
from shared.notifications import notify
from shared.notifications.whatsapp import SendStatus
from shared.settings import NotificationSettings, SmtpSettings, WhatsAppSettings


@pytest.fixture
def alert_cli(tmp_path, monkeypatch):
    settings = NotificationSettings(
        whatsapp=WhatsAppSettings(socket_path="/fake/socket", target="15550001111@s.whatsapp.net", timeout_seconds=60),
        smtp=SmtpSettings(email="smtp@example.com", app_password="secret", host="smtp.example.com", port=465),
        email_recipient="owner@example.com",
    )
    monkeypatch.setattr("shared.settings.get_recording_alert_settings", lambda: settings)
    monkeypatch.setenv("TRANSCRIPTION_STATE_DIR", str(tmp_path))
    send = Mock(return_value=SendStatus.ACCEPTED)
    mail = Mock(return_value=True)
    monkeypatch.setattr(notify, "send_whatsapp", send)
    monkeypatch.setattr(notify, "send_email", mail)

    def cli(*args):
        monkeypatch.setattr("sys.argv", ["alerts", *args])
        return alerts.main()

    return cli, send, mail


def saved_alerts(folder):
    with sqlite3.connect(folder / alerts.STATE_DB) as db:
        return db.execute("select kind,scope,status,channel from alerts order by kind,scope").fetchall()


def add_jobs(folder, *jobs):
    with sqlite3.connect(folder / "jobs.sqlite3") as db:
        db.execute("create table if not exists jobs(hash text primary key, cost integer, data text)")
        db.executemany("insert or replace into jobs values(?, 0, ?)", (
            (key, json.dumps(state | {"path": f"{key}.m4a", "error": "secret detail"}))
            for key, state in jobs
        ))


def test_new_issues_send_once_and_omit_private_fields(alert_cli, tmp_path, capsys):
    cli, send, mail = alert_cli
    month = f"{datetime.now():%Y-%m}"
    add_jobs(
        tmp_path,
        ("recording-a", {"stage": "held", "held_month": month, "intervention": "budget"}),
        ("recording-b", {"stage": "invalid", "intervention": "broken"}),
        ("recording-c", {"stage": "pending", "provider": "sarvam", "intervention": "credit", "key": "secret-label"}),
        ("recording-d", {"stage": "failed", "intervention": "transcription"}),
        ("recording-e", {"stage": "invalid"}),
        ("recording-f", {"stage": "held", "held_month": "2000-01", "intervention": "budget"}),
    )
    assert cli("--dry-run") == 0
    assert "transcription budget" in capsys.readouterr().out
    assert not (tmp_path / alerts.STATE_DB).exists()
    assert not (tmp_path / "alerts.lock").exists()
    send.assert_not_called()
    mail.assert_not_called()

    assert cli() == cli() == 0
    send.assert_called_once()
    message, settings = send.call_args.args
    for text in ("transcription budget", "could not be read", "Sarvam is out of credit", "Transcription has failed"):
        assert text in message
    for private in ("recording-a", "recording-b", "m4a", "secret", settings.target, str(tmp_path)):
        assert private not in message

    add_jobs(tmp_path, ("recording-c", {"stage": "done", "provider": "sarvam"}))
    assert cli() == 0
    add_jobs(tmp_path, ("new", {"stage": "pending", "provider": "sarvam", "intervention": "credit"}))
    assert cli() == 0
    assert send.call_count == 2
    assert "Sarvam is out of credit" in send.call_args.args[0]


def test_no_historical_issues_or_routine_success(alert_cli, tmp_path):
    cli, send, mail = alert_cli
    add_jobs(tmp_path, ("old", {"stage": "invalid"}), ("ok", {"stage": "done"}))
    assert cli("--transcription-exit", "0", "--summary-exit", "0") == 0
    send.assert_not_called()
    mail.assert_not_called()


def test_repeated_scheduled_failures_and_recovery(alert_cli):
    cli, send, _ = alert_cli
    for _ in range(alerts.REPEATED_FAILURES - 1):
        assert cli("--summary-exit", "1", "--transcription-exit", "1") == 0
    assert cli("--dry-run", "--summary-exit", "0", "--transcription-exit", "75") == 0
    send.assert_not_called()
    assert cli("--summary-exit", "1", "--transcription-exit", "1") == 0
    send.assert_called_once()
    message = send.call_args.args[0]
    assert "Summaries have failed" in message
    assert "Transcription has failed" in message
    assert cli("--summary-exit", "1") == 0
    send.assert_called_once()
    assert cli("--summary-exit", "0", "--transcription-exit", "0") == 0
    for _ in range(alerts.REPEATED_FAILURES):
        assert cli("--summary-exit", "1") == 0
    assert send.call_count == 2
    assert "Summaries have failed" in send.call_args.args[0]
    assert "Transcription has failed" not in send.call_args.args[0]


def test_summary_account_failure_does_not_escalate_to_generic_failure(alert_cli, tmp_path):
    cli, send, _ = alert_cli
    alerts.record_summary_account(tmp_path, True)
    for _ in range(alerts.REPEATED_FAILURES + 1):
        assert cli("--summary-exit", "1") == 0
    send.assert_called_once()
    assert "out of quota or signed out" in send.call_args.args[0]
    assert cli("--summary-exit", "0") == 0
    alerts.record_summary_account(tmp_path, True)
    assert cli("--summary-exit", "1") == 0
    assert send.call_count == 2


def test_available_alternate_keys_do_not_trigger_repeat_alerts(alert_cli, tmp_path):
    cli, send, mail = alert_cli
    add_jobs(tmp_path, ("watch", {"stage": "pending", "intervention": "credit-fallback"}))
    for _ in range(5):
        assert cli("--transcription-exit", "1") == 0
    add_jobs(tmp_path, ("watch", {"stage": "done"}))
    assert cli("--transcription-exit", "0") == 0
    send.assert_not_called()
    mail.assert_not_called()


def test_sync_flags_retain_state_until_an_explicit_clear(alert_cli):
    cli, send, _ = alert_cli
    assert cli("--sync-stale", "1", "--watch-incomplete", "1") == 0
    send.assert_called_once()
    message = send.call_args.args[0]
    assert "over 27 hours" in message
    assert "incomplete on the phone" in message
    assert cli() == 0
    assert cli("--sync-stale", "0") == 0
    assert cli("--sync-stale", "1") == 0
    assert send.call_count == 2
    message = send.call_args.args[0]
    assert "over 27 hours" in message
    assert "incomplete on the phone" not in message


def test_email_fallback_counts_as_delivered(alert_cli, tmp_path):
    cli, send, mail = alert_cli
    send.return_value = SendStatus.FAILED
    assert cli("--sync-stale", "1") == 0
    assert saved_alerts(tmp_path) == [("sync-stale", "sync", "accepted", "email")]
    assert mail.call_args.kwargs["recipient"] == "owner@example.com"
    assert mail.call_args.kwargs["subject"] == "Recordings need attention"
    assert "over 27 hours" in mail.call_args.kwargs["body"]
    send.return_value = SendStatus.ACCEPTED
    assert cli() == cli("--sync-stale", "1") == 0
    send.assert_called_once()
    mail.assert_called_once()


def test_alert_that_reached_neither_channel_goes_out_on_the_next_run(alert_cli, tmp_path):
    cli, send, mail = alert_cli
    send.return_value = SendStatus.FAILED
    mail.return_value = False
    for runs in (1, 2, 3, 4):
        assert cli("--sync-stale", "1") == 1
        assert saved_alerts(tmp_path) == [("sync-stale", "sync", "failed", None)]
        assert send.call_count == mail.call_count == runs
    send.return_value = SendStatus.ACCEPTED
    assert cli() == cli() == 0
    assert saved_alerts(tmp_path) == [("sync-stale", "sync", "accepted", "whatsapp")]
    assert send.call_count == 5
    assert mail.call_count == 4


def test_unconfirmed_alert_is_repeated_only_by_email(alert_cli, tmp_path):
    cli, send, mail = alert_cli
    send.return_value = SendStatus.UNKNOWN
    mail.return_value = False
    assert cli("--sync-stale", "1") == 1
    assert saved_alerts(tmp_path) == [("sync-stale", "sync", "unknown", None)]
    # A new problem still tries WhatsApp, and doesn't carry the unconfirmed one with it.
    send.return_value = SendStatus.ACCEPTED
    assert cli("--watch-incomplete", "1") == 1
    assert send.call_count == 2
    assert "incomplete on the phone" in send.call_args.args[0]
    assert "over 27 hours" not in send.call_args.args[0]
    mail.return_value = True
    assert cli() == cli() == 0
    assert "over 27 hours" in mail.call_args.kwargs["body"]
    assert "incomplete on the phone" not in mail.call_args.kwargs["body"]
    assert send.call_count == 2
    assert mail.call_count == 3
    assert saved_alerts(tmp_path) == [
        ("sync-stale", "sync", "accepted", "email"),
        ("watch-incomplete", "sync", "accepted", "whatsapp"),
    ]


def test_crash_during_a_send_leaves_the_alert_for_email(alert_cli, tmp_path):
    cli, send, mail = alert_cli
    send.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        cli("--sync-stale", "1")
    assert saved_alerts(tmp_path) == [("sync-stale", "sync", "unknown", None)]
    assert cli() == 0
    send.assert_called_once()
    mail.assert_called_once()


def test_resolved_alert_is_forgotten_whatever_its_status(alert_cli, tmp_path):
    cli, send, mail = alert_cli
    send.return_value = SendStatus.UNKNOWN
    mail.return_value = False
    assert cli("--sync-stale", "1") == 1
    assert cli("--sync-stale", "0") == 0
    assert saved_alerts(tmp_path) == []
    send.return_value = SendStatus.ACCEPTED
    assert cli("--sync-stale", "1") == 0
    assert send.call_count == 2


def test_state_from_an_earlier_version_is_emailed_once(alert_cli, tmp_path, capsys):
    cli, send, mail = alert_cli
    path = tmp_path / alerts.STATE_DB
    with sqlite3.connect(path) as db:
        db.executescript("""
            create table attempted(kind text, scope text, primary key(kind, scope));
            create table stages(stage text primary key, failures integer not null);
            insert into attempted values('sync-stale', 'sync'), ('transcription', 'fixed-since');
            insert into stages values('sync-stale', 1);
        """)
    before = path.read_bytes()
    assert cli("--dry-run") == 0
    assert "over 27 hours" in capsys.readouterr().out
    assert path.read_bytes() == before
    assert cli() == cli() == 0
    send.assert_not_called()
    mail.assert_called_once()
    assert saved_alerts(tmp_path) == [("sync-stale", "sync", "accepted", "email")]
    # Left alone, so an earlier version can still read its own table.
    with sqlite3.connect(path) as db:
        assert db.execute("select count(*) from attempted").fetchone() == (2,)

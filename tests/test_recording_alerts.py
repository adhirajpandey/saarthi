import json
import sqlite3
from datetime import datetime
from unittest.mock import Mock

import pytest

from scripts.transcribe_recordings import alerts
from shared.notifications import whatsapp
from shared.settings import WhatsAppSettings


@pytest.fixture
def alert_cli(tmp_path, monkeypatch):
    settings = WhatsAppSettings(socket_path="/fake/socket", target="15550001111@s.whatsapp.net", timeout_seconds=60)
    monkeypatch.setattr("shared.settings.get_recording_alert_whatsapp_settings", lambda: settings)
    monkeypatch.setenv("TRANSCRIPTION_STATE_DIR", str(tmp_path))
    available = Mock(return_value=True)
    send = Mock(return_value=True)
    monkeypatch.setattr(whatsapp, "whatsapp_available", available)
    monkeypatch.setattr(whatsapp, "send_whatsapp_message", send)

    def cli(*args):
        monkeypatch.setattr("sys.argv", ["alerts", *args])
        return alerts.main()

    return cli, available, send


def add_jobs(folder, *jobs):
    with sqlite3.connect(folder / "jobs.sqlite3") as db:
        db.execute("create table if not exists jobs(hash text primary key, cost integer, data text)")
        db.executemany("insert or replace into jobs values(?, 0, ?)", (
            (key, json.dumps(state | {"path": f"{key}.m4a", "error": "secret detail"}))
            for key, state in jobs
        ))


def test_new_issues_send_once_and_omit_private_fields(alert_cli, tmp_path, capsys):
    cli, available, send = alert_cli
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
    assert "monthly transcription budget" in capsys.readouterr().out
    assert not (tmp_path / alerts.STATE_DB).exists()
    assert not (tmp_path / "alerts.lock").exists()
    available.assert_not_called()
    send.assert_not_called()

    assert cli() == cli() == 0
    send.assert_called_once()
    message, settings = send.call_args.args
    for text in ("monthly transcription budget", "could not be read", "Sarvam refused transcription", "Transcription has failed"):
        assert text in message
    for private in ("recording-a", "recording-b", "m4a", "secret", settings.target, str(tmp_path)):
        assert private not in message

    add_jobs(tmp_path, ("recording-c", {"stage": "done", "provider": "sarvam"}))
    assert cli() == 0
    add_jobs(tmp_path, ("new", {"stage": "pending", "provider": "sarvam", "intervention": "credit"}))
    assert cli() == 0
    assert send.call_count == 2
    assert "Sarvam refused transcription" in send.call_args.args[0]


def test_no_historical_issues_or_routine_success(alert_cli, tmp_path):
    cli, available, send = alert_cli
    add_jobs(tmp_path, ("old", {"stage": "invalid"}), ("ok", {"stage": "done"}))
    assert cli("--transcription-exit", "0", "--summary-exit", "0") == 0
    available.assert_not_called()
    send.assert_not_called()


def test_repeated_scheduled_failures_and_recovery(alert_cli):
    cli, _, send = alert_cli
    for _ in range(alerts.REPEATED_FAILURES - 1):
        assert cli("--summary-exit", "1", "--transcription-exit", "1") == 0
    assert cli("--dry-run", "--summary-exit", "0", "--transcription-exit", "75") == 0
    send.assert_not_called()
    assert cli("--summary-exit", "1", "--transcription-exit", "1") == 0
    send.assert_called_once()
    message = send.call_args.args[0]
    assert "Recording summaries have failed repeatedly" in message
    assert "Transcription has failed" in message
    assert cli("--summary-exit", "1") == 0
    send.assert_called_once()
    assert cli("--summary-exit", "0", "--transcription-exit", "0") == 0
    for _ in range(alerts.REPEATED_FAILURES):
        assert cli("--summary-exit", "1") == 0
    assert send.call_count == 2
    assert "Recording summaries" in send.call_args.args[0]
    assert "Transcription has failed" not in send.call_args.args[0]


def test_summary_account_failure_does_not_escalate_to_generic_failure(alert_cli, tmp_path):
    cli, _, send = alert_cli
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
    cli, available, send = alert_cli
    add_jobs(tmp_path, ("watch", {"stage": "pending", "intervention": "credit-fallback"}))
    for _ in range(5):
        assert cli("--transcription-exit", "1") == 0
    add_jobs(tmp_path, ("watch", {"stage": "done"}))
    assert cli("--transcription-exit", "0") == 0
    available.assert_not_called()
    send.assert_not_called()


def test_sync_flags_retain_state_until_an_explicit_clear(alert_cli):
    cli, _, send = alert_cli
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


def test_known_transport_outage_waits_and_unconfirmed_send_is_not_repeated(alert_cli):
    cli, available, send = alert_cli
    available.return_value = False
    assert cli("--sync-stale", "1") == 1
    send.assert_not_called()
    available.return_value = True
    send.return_value = False
    assert cli() == 1
    assert cli() == 0
    send.assert_called_once()

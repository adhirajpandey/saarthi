"""Test the WhatsApp-then-email fallback with a fake SMTP server and no real sends."""

from email import message_from_string
from email.header import decode_header, make_header
import socket

import pytest

from shared.notifications import notify as notify_module
from shared.notifications.notify import Delivery, notify
from shared.notifications.whatsapp import SendStatus
from shared.settings import NotificationSettings, SmtpSettings, WhatsAppSettings

_SMTP = SmtpSettings(email="smtp@example.com", app_password="secret", host="smtp.example.com", port=465)


def _settings(socket_path="/fake/socket", **overrides):
    values = {"smtp": _SMTP, "email_recipient": "owner@example.com"} | overrides
    return NotificationSettings(
        whatsapp=WhatsAppSettings(
            socket_path=socket_path, target="15550001111@s.whatsapp.net", timeout_seconds=60
        ),
        **values,
    )


@pytest.fixture
def mailbox(monkeypatch):
    """Collect (recipient, parsed message) for each email instead of sending it."""
    sent = []

    class _FakeServer:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def login(self, *_args):
            pass

        def sendmail(self, _sender, recipient, raw):
            sent.append((recipient, message_from_string(raw)))

    monkeypatch.setattr(
        "shared.notifications.email.smtplib.SMTP_SSL", lambda *_args, **_kwargs: _FakeServer()
    )
    return sent


def _body(message):
    return message.get_payload(0).get_payload(decode=True).decode()


def _whatsapp(monkeypatch, status):
    calls = []
    monkeypatch.setattr(notify_module, "send_whatsapp", lambda *args: calls.append(args) or status)
    return calls


def test_accepted_whatsapp_sends_no_email(monkeypatch, mailbox):
    calls = _whatsapp(monkeypatch, SendStatus.ACCEPTED)
    assert notify("hello", _settings()) == Delivery(SendStatus.ACCEPTED, "whatsapp")
    assert len(calls) == 1
    assert mailbox == []


@pytest.mark.parametrize(("status", "reason"), [
    (SendStatus.FAILED, "WhatsApp couldn't send this message."),
    (SendStatus.UNKNOWN, "it may also have arrived there"),
])
def test_email_takes_over_when_whatsapp_does_not_accept(monkeypatch, mailbox, status, reason):
    calls = _whatsapp(monkeypatch, status)
    delivery = notify("*Recordings need attention*\nनमस्ते · one", _settings())
    assert delivery == Delivery(SendStatus.ACCEPTED, "email")
    assert delivery.accepted
    assert len(calls) == 1
    (recipient, message), = mailbox
    assert recipient == "owner@example.com"
    assert message["Subject"] == "Recordings need attention"
    assert "नमस्ते · one" in _body(message)
    assert reason in _body(message)


def test_missing_socket_falls_back_to_email(monkeypatch, mailbox, test_workspace):
    # A real connection attempt, to a path that doesn't exist.
    monkeypatch.setattr("shared.notifications.whatsapp.socket", socket)
    settings = _settings(str(test_workspace / "absent.sock"))
    assert notify("नमस्ते", settings) == Delivery(SendStatus.ACCEPTED, "email")
    (_, message), = mailbox
    assert str(make_header(decode_header(message["Subject"]))) == "नमस्ते"


@pytest.mark.parametrize("status", [SendStatus.FAILED, SendStatus.UNKNOWN])
def test_failure_of_both_keeps_what_whatsapp_reported(monkeypatch, status):
    _whatsapp(monkeypatch, status)
    monkeypatch.setattr(notify_module, "send_email", lambda **_: False)
    assert notify("hello", _settings()) == Delivery(status)
    assert notify("hello", _settings(smtp=None)) == Delivery(status)


def test_email_only_never_touches_whatsapp(monkeypatch, mailbox):
    calls = _whatsapp(monkeypatch, SendStatus.ACCEPTED)
    assert notify("hello", _settings(), email_only=True) == Delivery(SendStatus.ACCEPTED, "email")
    monkeypatch.setattr(notify_module, "send_email", lambda **_: False)
    assert notify("hello", _settings(), email_only=True) == Delivery(SendStatus.UNKNOWN)
    assert calls == []
    assert len(mailbox) == 1


def test_blank_message_is_never_sent(monkeypatch, mailbox):
    calls = _whatsapp(monkeypatch, SendStatus.ACCEPTED)
    assert notify(" \n ", _settings()) == Delivery(SendStatus.FAILED)
    assert calls == mailbox == []

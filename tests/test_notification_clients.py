"""Unit tests for notification transport clients."""

import errno
import smtplib
import socket

import pytest

from shared.notifications.email import _SmtpServer, send_email
from shared.settings import SmtpSettings


def test_send_email_success(monkeypatch) -> None:
    observed: dict[str, str] = {}

    class _FakeServer:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def login(self, email: str, password: str) -> None:
            observed["login_email"] = email
            observed["login_password"] = password

        def sendmail(self, sender: str, recipient: str, _raw: str) -> None:
            observed["sender"] = sender
            observed["recipient"] = recipient

    def _connect(host: str, port: int, timeout: float) -> _FakeServer:
        assert timeout > 0  # Without one, a silent server would hang the job.
        return _FakeServer()

    monkeypatch.setattr("shared.notifications.email._SmtpServer", _connect)

    sent = send_email(
        recipient="alerts@example.com",
        subject="Test",
        body="Body",
        smtp_settings=SmtpSettings(
            email="smtp@example.com",
            app_password="secret",
            host="smtp.example.com",
            port=465,
        ),
        sender_name="Saarthi",
    )

    assert sent is True
    assert observed["login_email"] == "smtp@example.com"
    assert observed["login_password"] == "secret"
    assert observed["recipient"] == "alerts@example.com"


def test_send_email_counts_a_bad_goodbye_as_sent(monkeypatch) -> None:
    class _RudeServer:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            raise smtplib.SMTPResponseException(421, b"closing")

        def login(self, *_args) -> None:
            pass

        def sendmail(self, *_args) -> None:
            pass

    monkeypatch.setattr("shared.notifications.email._SmtpServer", _RudeServer)

    assert send_email(
        recipient="alerts@example.com",
        subject="Test",
        body="Body",
        smtp_settings=SmtpSettings(
            email="smtp@example.com",
            app_password="secret",
            host="smtp.example.com",
            port=465,
        ),
    )


_REFUSED = smtplib.SMTPRecipientsRefused({"alerts@example.com": (550, b"no such user")})
_DROPPED = smtplib.SMTPServerDisconnected("Connection unexpectedly closed")


def _send(monkeypatch, failures, *, quit_error=None, seconds_per_attempt=0):
    """Fail each attempt at the given (stage, error), then succeed. Return the result and counts."""
    seen = {"connect": 0, "sendmail": 0, "pauses": 0, "clock": 0.0}
    failures = iter(failures)

    class _Server:
        def __init__(self, *_args, **_kwargs):
            seen["connect"] += 1
            seen["clock"] += seconds_per_attempt
            self.stage, self.error = next(failures, (None, None))
            self._fail_at("connect")

        def _fail_at(self, stage):
            if self.stage == stage:
                raise self.error

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            if quit_error:
                raise quit_error

        def login(self, *_args):
            self._fail_at("login")

        def sendmail(self, *_args):
            seen["sendmail"] += 1
            self._fail_at("sendmail")

    def _sleep(seconds):
        assert 0 < seconds <= 5
        seen["pauses"] += 1

    monkeypatch.setattr("shared.notifications.email._SmtpServer", _Server)
    monkeypatch.setattr("shared.notifications.email.time.sleep", _sleep)
    monkeypatch.setattr("shared.notifications.email.time.monotonic", lambda: seen["clock"])
    sent = send_email(
        recipient="alerts@example.com",
        subject="Test",
        body="Body",
        smtp_settings=SmtpSettings(
            email="smtp@example.com",
            app_password="hidden-password",
            host="smtp.example.com",
            port=465,
        ),
    )
    return sent, seen


@pytest.mark.parametrize(("stage", "error"), [
    ("connect", OSError(errno.ENETUNREACH, "Network is unreachable")),
    ("connect", TimeoutError("timed out")),
    ("connect", socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")),
    ("connect", smtplib.SMTPConnectError(421, b"try later")),
    ("login", _DROPPED),
    ("login", smtplib.SMTPAuthenticationError(454, b"temporary failure")),
    ("sendmail", smtplib.SMTPDataError(451, b"try later")),
])
def test_send_email_retries_temporary_failures(monkeypatch, caplog, stage, error) -> None:
    sent, seen = _send(monkeypatch, [(stage, error)] * 2)
    assert sent is True
    assert (seen["connect"], seen["pauses"]) == (3, 2)
    assert "attempt 1 of 3" in caplog.text
    assert "attempt 2 of 3" in caplog.text
    assert "hidden-password" not in caplog.text


def test_send_email_gives_up_after_three_attempts(monkeypatch, caplog) -> None:
    sent, seen = _send(monkeypatch, [("connect", OSError("smtp down"))] * 4)
    assert sent is False
    assert (seen["connect"], seen["pauses"]) == (3, 2)
    assert caplog.text.count("smtp down") == 3


@pytest.mark.parametrize(("stage", "error"), [
    ("connect", smtplib.SMTPConnectError(554, b"go away")),
    ("login", smtplib.SMTPAuthenticationError(535, b"bad credentials")),
    ("login", smtplib.SMTPNotSupportedError("no AUTH")),
    ("sendmail", _REFUSED),
    ("sendmail", smtplib.SMTPDataError(550, b"rejected")),
])
def test_send_email_does_not_retry_permanent_errors(monkeypatch, stage, error) -> None:
    # A temporary error while closing must not hide the permanent one.
    closing = smtplib.SMTPResponseException(421, b"closing")
    sent, seen = _send(monkeypatch, [(stage, error)], quit_error=closing)
    assert sent is False
    assert (seen["connect"], seen["pauses"]) == (1, 0)


@pytest.mark.parametrize("error", [_DROPPED, TimeoutError("timed out")])
def test_send_email_does_not_repeat_a_message_that_may_have_arrived(monkeypatch, error) -> None:
    sent, seen = _send(monkeypatch, [("sendmail", error)])
    assert sent is False
    assert seen["sendmail"] == 1


def test_send_email_starts_no_attempt_after_the_retry_window(monkeypatch) -> None:
    sent, seen = _send(monkeypatch, [("connect", TimeoutError())] * 3, seconds_per_attempt=30)
    assert sent is False
    assert seen["connect"] == 2


def test_connection_error_names_every_address_failure(monkeypatch) -> None:
    class _Socket:
        def __init__(self, family, *_args):
            self.family = family

        def settimeout(self, _seconds):
            pass

        def connect(self, _address):
            if self.family == socket.AF_INET:
                raise ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
            raise OSError(errno.ENETUNREACH, "Network is unreachable")

        def close(self):
            pass

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 465)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 465, 0, 0)),
    ])
    monkeypatch.setattr(socket, "socket", _Socket)

    with pytest.raises(OSError, match="Connection refused.*Network is unreachable"):
        _SmtpServer("smtp.example.com", 465, timeout=30)

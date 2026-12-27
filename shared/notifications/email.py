"""SMTP email sender."""

import logging
import smtplib
import socket
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from shared.settings import SmtpSettings

logger = logging.getLogger(__name__)
_CONNECT_TIMEOUT_SECONDS = 10
_TIMEOUT_SECONDS = 30
_MAX_ATTEMPTS = 3
_RETRY_PAUSE_SECONDS = 2
_RETRY_WINDOW_SECONDS = 60


class _SmtpServer(smtplib.SMTP_SSL):
    """Connect with a shorter timeout, and report the error from every address tried."""

    def _get_socket(self, host, port, timeout):
        try:
            sock = socket.create_connection(
                (host, port), _CONNECT_TIMEOUT_SECONDS, all_errors=True
            )
        except ExceptionGroup as group:
            # By default only the last address's error is raised, which hides the others.
            raise OSError("; ".join(str(exc) for exc in group.exceptions)) from group
        sock.settimeout(timeout)
        return self.context.wrap_socket(sock, server_hostname=host)


def _can_retry(error: OSError, sending: bool) -> bool:
    """Whether the failure may be temporary and the message certainly wasn't accepted."""
    if isinstance(error, smtplib.SMTPResponseException):
        return 400 <= error.smtp_code < 500
    if sending:
        return False
    return isinstance(error, smtplib.SMTPServerDisconnected) or not isinstance(
        error, smtplib.SMTPException
    )


def send_email(
    recipient: str,
    subject: str,
    body: str,
    smtp_settings: SmtpSettings,
    sender_name: str | None = None,
) -> bool:
    """Send an email using SMTP. True once the server has accepted it.

    Connection failures and temporary refusals are retried, unless the message may
    already have been accepted.
    """
    message = MIMEMultipart()
    if sender_name:
        message["From"] = f"{sender_name} <{smtp_settings.email}>"
    else:
        message["From"] = smtp_settings.email
    message["To"] = recipient
    message["Subject"] = subject
    message.attach(MIMEText(body, "plain"))
    raw = message.as_string()

    retry_until = time.monotonic() + _RETRY_WINDOW_SECONDS
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        sending = accepted = False
        failure: OSError | None = None
        try:
            with _SmtpServer(
                smtp_settings.host, smtp_settings.port, timeout=_TIMEOUT_SECONDS
            ) as server:
                try:
                    server.login(smtp_settings.email, smtp_settings.app_password)
                    sending = True
                    server.sendmail(smtp_settings.email, recipient, raw)
                    accepted = True
                except OSError as exc:
                    failure = exc  # Closing the connection can raise another error over this one.
                    raise
        except OSError as exc:  # Includes smtplib.SMTPException.
            if accepted:
                logger.warning(f"Email sent to {recipient}, but the server closed badly: {exc}")
                return True
            failure = failure or exc
            logger.error(
                f"Failed to send email (attempt {attempt} of {_MAX_ATTEMPTS}): {failure}"
            )
            if (
                attempt == _MAX_ATTEMPTS
                or not _can_retry(failure, sending)
                or time.monotonic() >= retry_until
            ):
                return False
            time.sleep(_RETRY_PAUSE_SECONDS)
        else:
            logger.info(f"Email sent successfully to {recipient}")
            return True
    return False

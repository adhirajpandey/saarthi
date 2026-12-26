"""Send a personal message through WhatsApp, with email as the fallback."""

import logging
from dataclasses import dataclass

from shared.notifications.email import send_email
from shared.notifications.whatsapp import SendStatus, send_whatsapp
from shared.settings import NotificationSettings

logger = logging.getLogger(__name__)
_MAX_SUBJECT_LENGTH = 100


@dataclass(frozen=True, slots=True)
class Delivery:
    """Whether a message was accepted, and the channel that accepted it."""

    status: SendStatus
    channel: str | None = None

    @property
    def accepted(self) -> bool:
        return self.status is SendStatus.ACCEPTED


def notify(message: str, settings: NotificationSettings, *, email_only: bool = False) -> Delivery:
    """Try WhatsApp, then email if WhatsApp refused the message or didn't confirm it.

    If neither accepts it, the status says whether WhatsApp may still have sent it.
    Repeat such a message with email_only, so WhatsApp can't show it twice.
    """
    if not message.strip():
        return Delivery(SendStatus.FAILED)

    status = SendStatus.UNKNOWN
    if not email_only:
        status = send_whatsapp(message, settings.whatsapp)
        if status is SendStatus.ACCEPTED:
            return Delivery(status, "whatsapp")

    if settings.smtp is None or settings.email_recipient is None:
        return Delivery(status)
    if status is SendStatus.UNKNOWN:
        reason = "WhatsApp didn't confirm this message, so it may also have arrived there."
    else:
        reason = "WhatsApp couldn't send this message."
    # WhatsApp marks bold text with asterisks.
    subject = message.strip().splitlines()[0].strip("* ")[:_MAX_SUBJECT_LENGTH]
    if send_email(
        recipient=settings.email_recipient,
        subject=subject,
        body=f"{message}\n\n{reason}\n",
        smtp_settings=settings.smtp,
        sender_name="Saarthi",
    ):
        return Delivery(SendStatus.ACCEPTED, "email")
    logger.error("Neither WhatsApp nor email accepted the message")
    return Delivery(status)

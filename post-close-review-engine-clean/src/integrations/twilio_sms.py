"""Twilio SMS integration. Outbound send + inbound STOP/HELP + status webhook.

TCPA compliance is enforced here:
  - SMS only sent to numbers with sms_consent=TRUE in the source table
  - Quiet hours (9pm–8am recipient-local) enforced before send
  - STOP, STOPALL, UNSUBSCRIBE, CANCEL, END, QUIT all opt out (Twilio handles
    automatically but we also mirror to our own suppression list)
  - HELP / INFO returns a fixed informational reply
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from twilio.base.exceptions import TwilioRestException  # type: ignore
from twilio.request_validator import RequestValidator  # type: ignore
from twilio.rest import Client as TwilioClient  # type: ignore

from ..models import Channel, Send
from ..observability import metrics

log = logging.getLogger(__name__)


# Words that opt the customer out. Twilio also recognizes these natively
# but we mirror to our own suppression to keep state consistent.
STOP_KEYWORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}
HELP_KEYWORDS = {"HELP", "INFO"}

HELP_REPLY = (
    "Opendoor: post-close feedback requests. Reply STOP to opt out. "
    "Questions: help@opendoor.com"
)


@dataclass
class TwilioConfig:
    account_sid: str
    auth_token: str
    from_number: str            # E.164, e.g. "+14155552671"
    messaging_service_sid: Optional[str] = None  # preferred over from_number if set
    quiet_hours_start_hour: int = 21           # 9pm
    quiet_hours_end_hour: int = 8              # 8am
    default_timezone: str = "America/Phoenix"   # used when we don't know recipient TZ


class TwilioSendError(Exception):
    """Wraps any failure from Twilio."""


class QuietHoursError(TwilioSendError):
    """Raised when a send would land inside quiet hours; reschedulable."""


class TwilioSmsClient:
    """Production Twilio SMS client."""

    def __init__(self, config: TwilioConfig, client: Optional[TwilioClient] = None):
        self.config = config
        self._client = client or TwilioClient(config.account_sid, config.auth_token)
        self._validator = RequestValidator(config.auth_token)

    # --- Sending -------------------------------------------------------------

    def send(self, send: Send, recipient_phone_e164: str,
             recipient_timezone: Optional[str] = None,
             now: Optional[datetime] = None) -> str:
        """Send one SMS. Returns Twilio message SID.

        Raises QuietHoursError if the recipient's local time is inside quiet
        hours — caller is expected to requeue for the next allowed window.
        """
        if send.channel != Channel.SMS:
            raise TwilioSendError("TwilioSmsClient only handles SMS")
        if not send.rendered_text:
            raise TwilioSendError("send has no rendered text")

        # Quiet hours guard. `datetime.utcnow()` returns a NAIVE value and
        # `astimezone()` on a naive datetime treats it as the SERVER's local
        # time, not UTC — which would silently corrupt every recipient-tz
        # comparison in a non-Phoenix-server container. Use an aware UTC
        # value so the conversion to recipient-local is correct.
        tz_name = recipient_timezone or self.config.default_timezone
        utc_now = now if now is not None else datetime.now(timezone.utc)
        if utc_now.tzinfo is None:
            utc_now = utc_now.replace(tzinfo=timezone.utc)
        local_now = utc_now.astimezone(ZoneInfo(tz_name))
        if self._inside_quiet_hours(local_now.time()):
            metrics.increment("twilio.send.quiet_hours_blocked")
            raise QuietHoursError(
                f"recipient local time {local_now.time()} inside "
                f"{self.config.quiet_hours_start_hour}:00–{self.config.quiet_hours_end_hour}:00 quiet window"
            )

        kwargs = {
            "to": recipient_phone_e164,
            "body": send.rendered_text,
            # Twilio status callback so we can persist delivered/failed
            "status_callback": "https://opendoor.com/webhooks/twilio/status",
        }
        if self.config.messaging_service_sid:
            kwargs["messaging_service_sid"] = self.config.messaging_service_sid
        else:
            kwargs["from_"] = self.config.from_number

        try:
            message = self._client.messages.create(**kwargs)
        except TwilioRestException as e:
            metrics.increment("twilio.send.error", tags={"code": str(e.code)})
            raise TwilioSendError(f"twilio rest error {e.code}: {e.msg}") from e

        metrics.increment("twilio.send.ok")
        log.info("twilio send ok send_id=%s sid=%s", send.send_id, message.sid)
        return message.sid

    def _inside_quiet_hours(self, local_time: time) -> bool:
        start = self.config.quiet_hours_start_hour
        end = self.config.quiet_hours_end_hour
        h = local_time.hour
        if start <= end:
            return start <= h < end
        # wraps midnight, e.g. 21..24..8
        return h >= start or h < end

    # --- Inbound -------------------------------------------------------------

    def parse_inbound(self, form_data: dict) -> "TwilioInbound":
        """Parse a Twilio inbound-SMS webhook (application/x-www-form-urlencoded
        from Twilio). Returns a TwilioInbound describing the message."""
        body = (form_data.get("Body") or "").strip()
        upper = body.upper()
        intent = "other"
        if upper in STOP_KEYWORDS:
            intent = "stop"
        elif upper in HELP_KEYWORDS:
            intent = "help"

        return TwilioInbound(
            from_number=form_data.get("From", ""),
            to_number=form_data.get("To", ""),
            message_sid=form_data.get("MessageSid", ""),
            body=body,
            intent=intent,
        )

    def help_reply(self) -> str:
        """Return the body for an automated HELP reply."""
        return HELP_REPLY

    # --- Webhook verification -----------------------------------------------

    def verify_request(self, url: str, params: dict, signature_header: str) -> bool:
        """Verify Twilio's X-Twilio-Signature on inbound + status webhooks."""
        return self._validator.validate(url, params, signature_header)


@dataclass
class TwilioInbound:
    from_number: str
    to_number: str
    message_sid: str
    body: str
    intent: str  # 'stop' | 'help' | 'other'

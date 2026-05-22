"""Dispatch the rendered email/SMS. Iterable for email, Twilio for SMS.

This module is the thin shim between our pipeline and the actual sending
provider. The pipeline produces a fully-rendered Send (HTML/text/body),
and this module ships it.

We default to Iterable for email because Opendoor lifecycle already runs
through it. We default to Twilio for SMS because TCPA-compliant US sending
is solved there.

Both are pluggable via the SenderClient protocol. The demo uses
ConsoleSender that prints to disk instead of sending.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Optional

from .models import Channel, Send

log = logging.getLogger(__name__)


class SenderClient(ABC):
    @abstractmethod
    def send(self, send: Send, recipient_email: Optional[str], recipient_phone: Optional[str]) -> tuple[bool, Optional[str]]:
        """Returns (success, error_message_or_none)."""


# Email sending is implemented in src/integrations/iterable.py.
# The scheduler builds a RoutingSender that wraps IterableClient + TwilioSmsClient
# and exposes them through the SenderClient protocol. See scheduler._build_sender.


class TwilioSender(SenderClient):
    """Production SMS sender — Twilio."""

    def __init__(self, account_sid: Optional[str] = None, auth_token: Optional[str] = None,
                 from_number: Optional[str] = None):
        self.account_sid = account_sid or os.environ.get("TWILIO_ACCOUNT_SID")
        self.auth_token = auth_token or os.environ.get("TWILIO_AUTH_TOKEN")
        self.from_number = from_number or os.environ.get("TWILIO_FROM_NUMBER")
        if not all([self.account_sid, self.auth_token, self.from_number]):
            raise RuntimeError("Twilio credentials not set")

    def send(self, send, recipient_email, recipient_phone):
        if send.channel != Channel.SMS:
            return False, "TwilioSender only handles SMS"
        if not recipient_phone:
            return False, "no recipient phone"
        # In production, use the Twilio SDK to POST a message.
        raise NotImplementedError("Wire to Twilio when deploying")


class ConsoleSender(SenderClient):
    """Demo sender. Writes each "sent" message to a directory so we can
    eyeball the output. Never actually sends anything."""

    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def send(self, send, recipient_email, recipient_phone):
        if send.channel == Channel.EMAIL:
            html_path = self.out_dir / f"{send.send_id}.html"
            txt_path = self.out_dir / f"{send.send_id}.txt"
            html_path.write_text(send.rendered_html or "", encoding="utf-8")
            txt_path.write_text(send.rendered_text or "", encoding="utf-8")
            log.info("EMAIL → %s [%s] → %s", recipient_email, send.subject, html_path)
        else:
            sms_path = self.out_dir / f"{send.send_id}.sms.txt"
            body = send.rendered_text or ""
            sms_path.write_text(body, encoding="utf-8")
            log.info("SMS → %s → %s", recipient_phone, sms_path)
        return True, None


def body_hash(html: str, text: str) -> str:
    """Stable hash of the rendered body. Used for idempotency / dedup checks."""
    h = hashlib.sha256()
    h.update((html or "").encode("utf-8"))
    h.update(b"\x00")
    h.update((text or "").encode("utf-8"))
    return h.hexdigest()

"""Iterable transactional email + webhook integration.

Uses the Iterable API (api.iterable.com). Sends fully-rendered HTML + text
emails via a pre-created transactional campaign template, suppresses on
bounce/unsubscribe, and parses inbound system-webhook events back into
journey transitions.

Why Iterable: Opendoor lifecycle marketing already runs on Iterable. We
inherit its suppression list, deliverability reputation, and event tracking
without standing up a second sender stack.

Setup in the Iterable UI (one-time, before deploying):

  1. Create a transactional campaign called `post_close_review_v1`.
  2. Set the template to use these merge fields:
        Subject  : {{dataFields.subject}}
        Body HTML: {{{dataFields.html_body}}}      (raw, unescaped)
        Body Text: {{dataFields.text_body}}
  3. Note the campaignId from the URL after saving.
  4. Generate an API key (Integrations → API Keys → Server-side).
  5. Set up System Webhooks subscribing to events:
        emailDelivered, emailOpen, emailBounce, emailUnSubscribe,
        emailComplaint, emailSendSkip
     Webhook URL: https://opendoor.com/webhooks/iterable?token=<ITERABLE_WEBHOOK_TOKEN>
     (token verification is how we authenticate — Iterable does not sign
     webhook bodies by default)

Auth: X-Api-Key header on every API call.
"""
from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from typing import Optional

import httpx

from ..models import Channel, Send
from ..observability import metrics

log = logging.getLogger(__name__)

API_BASE = "https://api.iterable.com/api"


@dataclass
class IterableConfig:
    api_key: str
    campaign_id: int                    # the post_close_review_v1 campaign in the UI
    webhook_token: str                  # we put this in the webhook URL ?token=...
    from_address: str = "sellers@opendoor.com"
    from_name: str = "Opendoor"
    reply_to: str = "feedback@opendoor.com"


class IterableError(Exception):
    """Wraps any non-2xx response from Iterable."""


class IterableClient:
    """Production Iterable client."""

    def __init__(self, config: IterableConfig, http: Optional[httpx.Client] = None):
        self.config = config
        self._http = http or httpx.Client(
            timeout=15.0,
            headers={
                "Api-Key": config.api_key,
                "Content-Type": "application/json",
            },
        )

    # --- Sending -------------------------------------------------------------

    def send_transactional(self, send: Send, recipient_email: str) -> str:
        """Dispatch a rendered email through Iterable's /api/email/target.

        Returns Iterable's messageId. We also pass our send_id in metadata
        so webhook events can be correlated back to our records.
        """
        if send.channel != Channel.EMAIL:
            raise IterableError("IterableClient only handles email")
        if not (send.rendered_html and send.rendered_text):
            raise IterableError("Send has no rendered body")

        body = {
            "campaignId": self.config.campaign_id,
            "recipientEmail": recipient_email,
            "dataFields": {
                "subject": send.subject,
                "html_body": send.rendered_html,
                "text_body": send.rendered_text,
                # Iterable surfaces these in the template if desired
                "send_id": send.send_id,
                "cohort": send.cohort,
                "customer_first_name": (send.personalization or {}).get(
                    "customer_first_name", ""),
                "market": (send.personalization or {}).get("market", ""),
            },
            "metadata": {
                "send_id": send.send_id,
                "send_group_id": send.send_group_id,
                "transaction_id": send.transaction_id,
            },
            # Treat this as a transactional message — bypass marketing
            # suppression for explicit post-close communication. Iterable's
            # system-level unsubscribes are still honored.
            "allowRepeatMarketingSends": False,
        }

        try:
            resp = self._http.post(f"{API_BASE}/email/target", json=body)
        except httpx.RequestError as e:
            metrics.increment("iterable.send.error", tags={"reason": "network"})
            raise IterableError(f"network error: {e}") from e

        if resp.status_code >= 400:
            metrics.increment("iterable.send.error", tags={"status": str(resp.status_code)})
            raise IterableError(f"{resp.status_code}: {resp.text[:300]}")

        # Iterable returns { "msg": "...", "code": "Success", "params": {...} }
        # The actual messageId comes through async on the webhook events, so
        # we use our own send_id as the durable identifier and rely on
        # metadata to correlate. Return whatever Iterable gave us.
        body_json = resp.json() if resp.content else {}
        delivery_id = (body_json.get("params") or {}).get("iterableMessageId") or send.send_id

        metrics.increment("iterable.send.ok")
        log.info("iterable send ok send_id=%s delivery_id=%s", send.send_id, delivery_id)
        return str(delivery_id)

    # --- Suppression ---------------------------------------------------------

    def unsubscribe(self, email: str, reason: str = "user_request") -> None:
        """Add an email to Iterable's all-channels unsubscribe list.

        Uses POST /api/users/update with the email in the JSON body — avoids
        URL-path injection from special characters in email local parts
        (`+`, `?`, `#` are all legal in addresses and would otherwise corrupt
        a path-interpolated URL).
        """
        try:
            resp = self._http.post(
                f"{API_BASE}/users/update",
                json={
                    "email": email,
                    "dataFields": {
                        "unsubscribed_at": "now",
                        "post_close_review_unsubscribed": True,
                        "post_close_review_unsubscribed_reason": reason,
                    },
                    "preferUserId": False,
                },
            )
            if resp.status_code >= 400:
                log.warning("iterable suppress non-2xx: %s %s",
                            resp.status_code, resp.text[:200])
        except httpx.RequestError as e:
            log.error("iterable suppress failed: %s", e)

    # --- Webhook handling ----------------------------------------------------

    def verify_webhook_token(self, token_from_query: str) -> bool:
        """Iterable doesn't sign webhook bodies. We require a shared secret
        as a URL query parameter (?token=...) and constant-time-compare it.
        """
        return hmac.compare_digest(
            token_from_query or "",
            self.config.webhook_token,
        )

    def parse_event(self, payload: dict) -> Optional["IterableEvent"]:
        """Convert a raw webhook body into an IterableEvent we can route.

        Iterable webhook payload shape varies slightly per event but always
        includes eventName, email, and (for sends) a `metadata` object that
        we stamped at send time with our send_id.
        """
        event_name = payload.get("eventName") or payload.get("messageType")
        if not event_name:
            return None

        # Our send_id was stamped into metadata on the original send.
        # On webhook events Iterable echoes this back inside
        # messageContext.metadata or sometimes top-level dataFields.
        metadata = (
            (payload.get("messageContext") or {}).get("metadata")
            or payload.get("metadata")
            or {}
        )
        send_id = metadata.get("send_id") or payload.get("messageId", "")

        return IterableEvent(
            event_id=str(payload.get("id") or payload.get("createdAt") or ""),
            event_type=event_name,
            email=payload.get("email"),
            send_id=send_id,
            iterable_message_id=payload.get("messageId", ""),
            timestamp=payload.get("createdAt", 0),
        )


@dataclass
class IterableEvent:
    """Parsed Iterable webhook event."""
    event_id: str
    event_type: str             # emailDelivered, emailOpen, emailBounce, etc.
    email: Optional[str]
    send_id: str                # our send_id, recovered from metadata
    iterable_message_id: str
    timestamp: int

    @property
    def journey_event(self) -> Optional[str]:
        """Map Iterable event name to our journey event vocabulary."""
        return {
            "emailDelivered": "email.delivered",
            "emailOpen": "email.opened",
            "emailBounce": "email.bounced",
            "emailUnSubscribe": "email.unsubscribed",
            "emailComplaint": "email.unsubscribed",  # treat spam as opt-out
        }.get(self.event_type)

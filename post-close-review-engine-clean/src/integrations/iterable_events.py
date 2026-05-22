"""Iterable track-event integration (replaces the direct send pattern).

Why this exists: opendoor's lifecycle marketing team owns the iterable
journey + template + send mechanics. They asked us to emit a track event
when a customer becomes eligible (5 days post-close), and they configure
the iterable journey to listen for that event, send the email, and capture
the score-button clicks.

This file is the new pattern. The old `iterable.py` posts to
`/api/email/target` and ships fully-rendered HTML; that path is deprecated
but kept on disk until cutover is verified end-to-end against the live
iterable journey.

Setup in the Iterable UI (one-time, marketing-side, before deploying):

  1. Register the event `post_close_review_eligible` (auto-registers on
     first call; declaring it in the UI makes journey-building cleaner).
  2. Create transactional template `post_close_review_v1` using
     `docs/templates/iterable_email_v1.html` and the merge fields from
     `docs/iterable_journey_spec.md`.
  3. Build a journey: entry = the event above, send the template, optional
     reminder branch after 4 days.
  4. Generate a track-scoped API key (Integrations → API Keys → choose
     "track-only" / limited scope; we don't need full server-side).
  5. Set up System Webhooks for emailDelivered, emailOpen, emailBounce,
     emailUnSubscribe, emailComplaint with URL:
        https://opendoor.com/webhooks/iterable?token=<ITERABLE_WEBHOOK_TOKEN>

Auth: `Api-Key` header on every request.
"""
from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass
from typing import Optional
from urllib.parse import quote

import httpx

from ..models import Channel, Send
from ..observability import metrics
from ..sentiment import sign_rating_url

log = logging.getLogger(__name__)

API_BASE = "https://api.iterable.com/api"

# Where the sentiment callback lives. Must match the SENTIMENT_BASE_URL in
# src/render.py so rating clicks land on our backend.
SENTIMENT_BASE_URL = "https://opendoor.com/r"

# Name of the iterable event the journey listens for.
EVENT_POST_CLOSE_REVIEW_ELIGIBLE = "post_close_review_eligible"


@dataclass
class IterableEventsConfig:
    """Track-event scoped iterable config.

    We deliberately do NOT need a campaignId here — the campaign lives in
    the iterable journey, not in code. Marketing owns it.
    """
    api_key: str                        # track-scoped key
    webhook_token: str                  # shared secret in webhook URL ?token=...
    sentiment_url_secret: str = ""      # HMAC key for /r URL tokens (S4)


class IterableError(Exception):
    """Wraps any non-2xx response from Iterable."""


class IterableEventsClient:
    """Event-driven iterable client. Emits track events; iterable journeys
    handle the actual send."""

    def __init__(self, config: IterableEventsConfig,
                 http: Optional[httpx.Client] = None):
        self.config = config
        self._http = http or httpx.Client(
            timeout=15.0,
            headers={
                "Api-Key": config.api_key,
                "Content-Type": "application/json",
            },
        )

    # --- Sending -------------------------------------------------------------

    def track_event(self, send: Send, recipient_email: str) -> str:
        """Emit `post_close_review_eligible` so the iterable journey can fire.

        Returns iterable's response id (or our send_id if iterable doesn't
        echo one). We rely on `data_fields.send_id` as the durable
        correlation key so webhook events tie back to our records.

        Body copy is owned by the iterable template; we only ship identity +
        market/close metadata + the 5 rating URLs.
        """
        if send.channel != Channel.EMAIL:
            raise IterableError("IterableEventsClient only handles email")

        p = send.personalization or {}

        # 10-point rating scale: rating_url_1 through rating_url_10.
        # The iterable template wires each of its 10 buttons to one of these.
        # Each URL carries an HMAC token bound to (send_id, rating); the
        # server verifies it on /r/{send_id} so a leaked URL can't be
        # replayed to forge a different rating.
        secret = self.config.sentiment_url_secret
        rating_urls = {}
        for n in range(1, 11):
            url = f"{SENTIMENT_BASE_URL}/{quote(send.send_id)}?r={n}"
            if secret:
                url += f"&t={sign_rating_url(secret, send.send_id, n)}"
            rating_urls[f"rating_url_{n}"] = url

        data_fields = {
            "send_id": send.send_id,
            "send_group_id": send.send_group_id,
            "transaction_id": send.transaction_id,
            "customer_first_name": p.get("customer_first_name", ""),
            "market": p.get("market", ""),
            "close_date": p.get("close_date", ""),
            "transaction_type": p.get("transaction_type", ""),
            # Street-only address (e.g. "123 Main St") from DWH.DW.AX_ADDRESSES.
            # Used by the iterable template for personalization in the email body
            # ("thanks for closing on your home at {{street_address}}").
            "street_address": p.get("street_address", ""),
            # Marketing-segmentation flag. True if any AX_LEADS row for this
            # flip came through an agent channel. Iterable's journey doesn't
            # branch on this in v1 (everyone gets the same email), but the
            # field is recorded so we can analyze agent vs homeowner
            # response rates post-hoc.
            "is_agent": bool(p.get("is_agent", False)),
            **rating_urls,
        }

        body = {
            "eventName": EVENT_POST_CLOSE_REVIEW_ELIGIBLE,
            "email": recipient_email,
            "dataFields": data_fields,
            # Idempotency: iterable dedupes on (email, eventName, id) if we
            # supply id. Use send_id so a retry can't fire twice.
            "id": send.send_id,
            "createNewFields": True,
        }

        try:
            resp = self._http.post(f"{API_BASE}/events/track", json=body)
        except httpx.RequestError as e:
            metrics.increment("iterable.track.error", tags={"reason": "network"})
            raise IterableError(f"network error: {e}") from e

        if resp.status_code >= 400:
            metrics.increment("iterable.track.error",
                              tags={"status": str(resp.status_code)})
            raise IterableError(f"{resp.status_code}: {resp.text[:300]}")

        body_json = resp.json() if resp.content else {}
        # iterable returns { "code": "Success", "msg": "...", "params": {...} }
        ok = (body_json.get("code") == "Success")
        if not ok:
            metrics.increment("iterable.track.error",
                              tags={"code": str(body_json.get("code"))})
            raise IterableError(f"non-success: {body_json}")

        metrics.increment("iterable.track.ok")
        log.info("iterable track ok send_id=%s event=%s",
                 send.send_id, EVENT_POST_CLOSE_REVIEW_ELIGIBLE)
        return send.send_id

    # --- Suppression ---------------------------------------------------------

    def unsubscribe(self, email: str, reason: str = "user_request") -> None:
        """Push an unsubscribe upstream so iterable stops sending. This is
        only needed when WE detect an unsub (e.g. user replies STOP, or cx
        sets a do-not-contact flag). Iterable's own unsub link is handled
        natively and surfaces back to us via webhook."""
        try:
            self._http.post(
                f"{API_BASE}/users/update",
                json={
                    "email": email,
                    "dataFields": {
                        "post_close_review_unsubscribed": True,
                        "post_close_review_unsubscribed_reason": reason,
                    },
                    "preferUserId": False,
                },
            )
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

    def parse_event(self, payload: dict) -> Optional["IterableInboundEvent"]:
        """Convert a raw webhook body into an event we can route.

        The track-event flow uses the same webhook shape as the direct-send
        flow, so this is essentially the same as in `iterable.py`. We pull
        our send_id back out of dataFields where the iterable template
        echoes it.
        """
        event_name = payload.get("eventName") or payload.get("messageType")
        if not event_name:
            return None

        data_fields = (
            (payload.get("messageContext") or {}).get("dataFields")
            or payload.get("dataFields")
            or {}
        )
        send_id = (
            data_fields.get("send_id")
            or payload.get("messageId", "")
        )

        return IterableInboundEvent(
            event_id=str(payload.get("id") or payload.get("createdAt") or ""),
            event_type=event_name,
            email=payload.get("email"),
            send_id=send_id,
            iterable_message_id=payload.get("messageId", ""),
            timestamp=payload.get("createdAt", 0),
        )


@dataclass
class IterableInboundEvent:
    """Parsed Iterable webhook event."""
    event_id: str
    event_type: str             # emailDelivered, emailOpen, emailBounce, etc.
    email: Optional[str]
    send_id: str                # our send_id, recovered from dataFields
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

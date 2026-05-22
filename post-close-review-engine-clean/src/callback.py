"""HTTP endpoint that handles the sentiment-tap click.

When a customer taps a rating in the email, their browser hits:
    GET /sentiment/<send_id>?r=8

This module is the handler. Wire it into whatever HTTP framework Opendoor
uses, the function signature below is framework-agnostic so it slots into
Flask, FastAPI, or AWS Lambda equally well.

The endpoint:
  1. Looks up the send to confirm it exists
  2. Calls record_sentiment() to log + decide destination
  3. Persists the response to Snowflake
  4. Fires Slack alert if rating is below POSITIVE_THRESHOLD
  5. Returns a 302 redirect to the destination URL

This file is deliberately thin, the routing logic lives in sentiment.py
so it stays testable in isolation.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .sentiment import (
    record_sentiment,
    POSITIVE_THRESHOLD,
    RATING_MIN,
    RATING_MAX,
)
from .storage import Storage
from .alerts import cx_alert_for_negative


@dataclass
class HttpResponse:
    status: int
    location: Optional[str] = None
    body: Optional[str] = None


def handle_sentiment_tap(
    send_id: str,
    rating_param: str,
    storage: Storage,
    user_agent: Optional[str] = None,
    referer: Optional[str] = None,
) -> HttpResponse:
    """Handle a GET /sentiment/<send_id>?r=<rating>.

    Returns an HttpResponse the caller serializes for its framework.
    """
    # Validate rating
    try:
        rating = int(rating_param)
    except (TypeError, ValueError):
        return HttpResponse(status=400, body="bad rating")
    if not (RATING_MIN <= rating <= RATING_MAX):
        return HttpResponse(
            status=400,
            body=f"rating must be {RATING_MIN}..{RATING_MAX}",
        )

    # Look up the send
    send = storage.get_send(send_id)
    if send is None:
        return HttpResponse(status=404, body="send not found")

    # Has this send already been rated? If so, honor the latest rating but
    # don't re-fire CX alerts. (Customer may retap from a different device.)
    existing = storage.get_latest_sentiment_for_send(send_id)
    already_alerted = (
        existing is not None and existing.rating < POSITIVE_THRESHOLD
    )

    # Record + route. No per-market balance lookup in v1 — picker is a
    # flat 50/50 between Trustpilot and BBB.
    response, redirect_url = record_sentiment(
        send_id=send_id,
        send_group_id=send.send_group_id,
        rating=rating,
        market=send.personalization.get("market", ""),
        user_agent=user_agent,
        referer=referer,
    )

    storage.put_sentiment_response(response)

    # CX alert for new negatives
    if rating < POSITIVE_THRESHOLD and not already_alerted:
        cx_alert_for_negative(
            send_id=send_id,
            customer_id=send.customer_id,
            transaction_id=send.transaction_id,
            rating=rating,
            market=send.personalization.get("market", ""),
        )

    return HttpResponse(status=302, location=redirect_url)

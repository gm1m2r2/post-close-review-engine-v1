"""Sentiment-aware routing.

When a customer taps one of the 10 rating buttons in the email (or the link
in the SMS), they hit `record_sentiment()`. This module:

  1. Records the rating against the send
  2. Picks the right destination
  3. Returns a redirect URL the customer's browser will follow

Routing rules (10-point scale):
  rating ≥ POSITIVE_THRESHOLD (8-10) → public review platform.
       v1 routes 50/50 between Trustpilot and BBB. No load balancer,
       no per-market signal. The split is uniformly random.
  rating < POSITIVE_THRESHOLD (1-7)  → CX queue. Customer sees a thank-you
       page; no public review ask. CX gets a Slack alert.

To change the cutoff (e.g. NPS-style 9-10 only), edit POSITIVE_THRESHOLD
below. No other code changes needed.

We do NOT block negative reviews from being posted publicly. The thank-you
page still includes a plain "if you'd like to leave a review anywhere, here
are the links" footer. Suppressing negative reviews would violate platform
TOS, and would be the wrong thing to do.

Earlier versions of this module had a per-market inverse-frequency load
balancer that distributed positive responders across Google, Trustpilot,
and Zillow weighted by which platform was most under-indexed. We dropped
all of that in favor of a flat 50/50 — fewer moving parts to reason about,
and the platform-counts signal turned out to be noisy at our v1 volume.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime
from typing import Optional

from .models import Platform, SentimentResponse


# Rating scale + threshold. Change POSITIVE_THRESHOLD to adjust the cutoff
# between "send them to a review platform" and "send them to CX".
RATING_MIN = 1
RATING_MAX = 10
POSITIVE_THRESHOLD = 8  # ratings >= this go to a public platform


# Length (hex chars) of the HMAC token appended to outbound rating URLs.
# 16 hex chars = 64 bits — enough to defeat brute-force forging of a token
# for a known send_id+rating, short enough to keep the URL manageable.
RATING_URL_TOKEN_LEN = 16


def sign_rating_url(secret: str, send_id: str, rating: int) -> str:
    """Return the short HMAC token appended to /r/{send_id}?r=N&t=...

    Signing each (send_id, rating) pair binds a token to one specific rating
    button so a leak of the r=1 URL doesn't authorize an r=10 forge.
    """
    payload = f"{send_id}:{rating}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return digest[:RATING_URL_TOKEN_LEN]


def verify_rating_url(secret: str, send_id: str, rating: int, token: str) -> bool:
    """Constant-time verify a token for a /r/{send_id}?r=N&t=token URL."""
    expected = sign_rating_url(secret, send_id, rating)
    return hmac.compare_digest(expected, token or "")


# Public review platforms a positive responder can be routed to. v1 splits
# 50/50; if we want to skew later, add a (Platform, weight) tuple list and
# sample from that instead.
POSITIVE_PLATFORMS: tuple[Platform, ...] = (Platform.TRUSTPILOT, Platform.BBB)


def pick_platform(
    market: str,
    rating: int,
    rng: Optional[secrets.SystemRandom] = None,
) -> Platform:
    """Choose which platform to route a responder to.

    For negative responders (rating < POSITIVE_THRESHOLD) we always return
    CX_QUEUE. For positive responders we pick uniformly at random between
    Trustpilot and BBB — no per-market weighting, no platform-balance
    signal. Over a large enough sample the split is 50/50.

    `market` is accepted for backwards-compatibility with callers but is
    unused in v1. Keep it in the signature so a future re-introduction of
    per-market routing doesn't require touching every callsite.
    """
    if rating < POSITIVE_THRESHOLD:
        return Platform.CX_QUEUE

    rng = rng or secrets.SystemRandom()
    return rng.choice(POSITIVE_PLATFORMS)


def review_url(
    platform: Platform,
    market: str,
    send_id: str,
) -> str:
    """Return the URL we redirect a happy customer to.

    These URLs are real Opendoor profile pages with UTM tagging so
    attribution.py can correlate posted reviews back to a send.

    `market` is accepted but unused — Trustpilot and BBB both have a
    single Opendoor profile, not per-market profiles. Kept in the
    signature for forward-compat.
    """
    base = {
        Platform.TRUSTPILOT: "https://www.trustpilot.com/evaluate/opendoor.com",
        Platform.BBB: (
            "https://www.bbb.org/us/az/tempe/profile/"
            "real-estate-services/opendoor-1126-1000060421/leave-a-review"
        ),
        Platform.CX_QUEUE: "https://opendoor.com/feedback/{send_id}",
    }[platform]

    url = base.format(send_id=send_id)

    # UTM tagging for attribution. Trustpilot strips utms in its evaluate
    # flow; BBB does not pass them through to its review-submit page. We
    # attach them anyway — attribution.py uses sentiment-tap timing as the
    # primary match signal and UTMs as a soft confirmation when present.
    sep = "&" if "?" in url else "?"
    return (
        f"{url}{sep}utm_source=opendoor&utm_medium=email"
        f"&utm_campaign=post_close_review&utm_content={send_id}"
    )


def cx_thankyou_url(send_id: str) -> str:
    """Thank-you page shown to customers who rated 1-3.
    Page also includes a soft "if you'd still like to leave a review
    anywhere, here are the links" footer — we never block negative reviews."""
    return f"https://opendoor.com/feedback/thanks/{send_id}"


def record_sentiment(
    send_id: str,
    send_group_id: str,
    rating: int,
    market: str,
    user_agent: Optional[str] = None,
    referer: Optional[str] = None,
) -> tuple[SentimentResponse, str]:
    """Record the sentiment tap, decide where to send the customer,
    return both the response object (to persist) and the redirect URL.
    """
    if not (RATING_MIN <= rating <= RATING_MAX):
        raise ValueError(
            f"rating must be {RATING_MIN}..{RATING_MAX}, got {rating}"
        )

    platform = pick_platform(market, rating)

    response = SentimentResponse(
        response_id="resp_" + secrets.token_urlsafe(12),
        send_id=send_id,
        send_group_id=send_group_id,
        rating=rating,
        captured_at=datetime.utcnow(),
        routed_to=platform,
        user_agent=user_agent,
        referer=referer,
    )

    if platform == Platform.CX_QUEUE:
        return response, cx_thankyou_url(send_id)
    return response, review_url(platform, market, send_id)

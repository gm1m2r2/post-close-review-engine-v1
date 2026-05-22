"""Attribution. Poll review-platform APIs, detect new reviews, probabilistically
match them back to sends.

Click-through is a vanity metric. Real success is: did we cause this review
to be posted? We can't always know — review-platform APIs don't tell us which
session led to a post. So we attribute probabilistically using three signals:

  1. Timing — posted within 14 days of a positive sentiment tap on the
     same market is a strong signal.
  2. Sentiment rating match — a 4-tap and a 4-star review is a fair match.
  3. UTM data when the platform preserves it (Google + Zillow sometimes do).

Unmatched reviews still count toward total volume. We report two numbers:
  - "Reviews posted" (everything we detect)
  - "Attributable reviews" (matched_send_id != null, confidence >= 0.6)
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Optional

from .models import Platform, ReviewPost
from .storage import Storage

log = logging.getLogger(__name__)


# Match weights, summed → match_confidence ∈ [0, 1]
W_TIMING = 0.45  # posted within window of a sentiment tap
W_RATING = 0.30  # post rating equals sentiment rating
W_UTM    = 0.25  # platform preserved the send_id in utm_content


def match_review_to_send(
    post: ReviewPost,
    storage: Storage,
    timing_window_days: int = 14,
) -> tuple[Optional[str], float]:
    """Find the most likely send_id this review came from.
    Returns (send_id, confidence). (None, 0.0) if nothing matches well.
    """
    # Best signal: UTM content from the URL that landed them on the review page
    # If we stamped utm_content=<send_id> and the platform preserved it, we get
    # a deterministic match. We treat that as 0.95 confidence — not 1.0, because
    # in theory the customer could have forwarded the link.
    if post.matched_send_id:  # set by the platform fetcher if UTM preserved
        return post.matched_send_id, 0.95

    # Otherwise: look at recent sentiment-tapped sends in this market
    # within the timing window. This is approximate — for v1, that's OK.
    candidates = _candidate_sends(storage, post, timing_window_days)
    if not candidates:
        return None, 0.0

    best_send_id = None
    best_score = 0.0
    for send_id, sentiment_rating, sent_days_ago in candidates:
        score = 0.0
        # Timing: linear decay over the window
        score += W_TIMING * max(0, 1 - sent_days_ago / timing_window_days)
        # Rating match: normalize the 1-10 sentiment onto the platform's
        # 1-5 review scale before comparing — Google, Trustpilot, and Zillow
        # all use 5-star ratings. Without normalization, diff is always >=3
        # for any positive sentiment and the rating-match weight is dead.
        if post.rating is not None and sentiment_rating is not None:
            diff = abs(post.rating - _scale_10_to_5(sentiment_rating))
            if diff == 0:
                score += W_RATING
            elif diff == 1:
                score += W_RATING * 0.5
        # UTM bonus handled in the early return above

        if score > best_score:
            best_score = score
            best_send_id = send_id

    return (best_send_id if best_score >= 0.4 else None), best_score


def _scale_10_to_5(rating_10: int) -> int:
    """Map a 1-10 sentiment rating onto the platform-native 1-5 scale.

    Buckets: {1,2}->1, {3,4}->2, {5,6}->3, {7,8}->4, {9,10}->5.
    """
    return max(1, min(5, (rating_10 + 1) // 2))


def _candidate_sends(
    storage: Storage,
    post: ReviewPost,
    timing_window_days: int,
) -> list[tuple[str, Optional[int], float]]:
    """Return list of (send_id, sentiment_rating_if_any, days_since_send).

    In prod, this is a Snowflake query joining sends and sentiment_responses
    by market within the window. In the in-memory demo it walks the store.
    """
    if not hasattr(storage, "_sends"):
        # Production path — would query Snowflake. Omitted here.
        return []
    # In-memory probe (for the demo only)
    candidates = []
    for send_id, send in storage._sends.items():  # type: ignore[attr-defined]
        if send.personalization.get("market") != post.market:
            continue
        if not send.sent_at:
            continue
        delta = (post.posted_at - send.sent_at).days
        if not (0 <= delta <= timing_window_days):
            continue
        # Latest sentiment for the send if any
        responses = storage._sentiment.get(send_id, [])  # type: ignore[attr-defined]
        sentiment = responses[-1].rating if responses else None
        candidates.append((send_id, sentiment, float(delta)))
    return candidates


# =============================================================================
# Platform pollers — production stubs
# =============================================================================

def poll_trustpilot_reviews(since: datetime) -> list[ReviewPost]:
    """Poll Trustpilot Business API for new opendoor.com reviews.
    Trustpilot is single-domain so no market filter on this side.
    """
    log.debug("[stub] poll_trustpilot_reviews since=%s", since)
    return []


def poll_bbb_reviews(since: datetime) -> list[ReviewPost]:
    """BBB doesn't expose a public reviews API for their business profiles.
    Production options: (a) BBB-Reports-as-a-Service via the BBB national
    feed (paid, monthly snapshot); (b) lightweight HTML scrape of the
    /customer-reviews page on a polite cadence (BBB allows this).

    Stub returns an empty list. Once we wire up a real fetch, ReviewPost
    rows should set platform=Platform.BBB.
    """
    log.debug("[stub] poll_bbb_reviews since=%s", since)
    return []


def run_attribution_pass(
    storage: Storage,
    markets: list[str],
    lookback_days: int = 14,
) -> dict:
    """Pull recent reviews from all platforms, match to sends, persist.
    Run this every ~6 hours."""
    since = datetime.utcnow() - timedelta(days=lookback_days)
    summary = {"detected": 0, "matched": 0, "unmatched": 0}

    posts: list[ReviewPost] = []
    posts.extend(poll_trustpilot_reviews(since))
    posts.extend(poll_bbb_reviews(since))
    # `markets` retained in the signature for backwards compatibility with
    # the scheduler entrypoint; both Trustpilot and BBB poll the single
    # Opendoor profile, so no per-market fanout in v1.
    _ = markets

    for post in posts:
        send_id, conf = match_review_to_send(post, storage)
        post.matched_send_id = send_id
        post.match_confidence = conf
        storage.put_review_post(post)
        summary["detected"] += 1
        if send_id and conf >= 0.6:
            summary["matched"] += 1
        else:
            summary["unmatched"] += 1

    log.info("Attribution pass: %s", summary)
    return summary

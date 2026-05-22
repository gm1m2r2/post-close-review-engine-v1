"""Test the sentiment routing (10-point scale, 50/50 Trustpilot/BBB).

The v1 picker has no load balancer and no per-market signal:
  rating < POSITIVE_THRESHOLD  → CX_QUEUE
  rating >= POSITIVE_THRESHOLD → uniform random between TRUSTPILOT and BBB

These tests pin that behavior plus the URL shapes the picker hands back.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest

from src.models import Platform
from src.sentiment import (
    POSITIVE_PLATFORMS,
    POSITIVE_THRESHOLD,
    RATING_MIN,
    RATING_MAX,
    pick_platform,
    record_sentiment,
    review_url,
)


class TestPickPlatform:
    def test_only_two_positive_platforms(self):
        """We deliberately removed Google and Zillow in v1."""
        assert set(POSITIVE_PLATFORMS) == {Platform.TRUSTPILOT, Platform.BBB}

    def test_negative_ratings_always_route_to_cx(self):
        # Anything below POSITIVE_THRESHOLD goes to CX
        for rating in range(RATING_MIN, POSITIVE_THRESHOLD):
            assert pick_platform("Phoenix", rating) == Platform.CX_QUEUE

    def test_positive_ratings_route_to_trustpilot_or_bbb(self):
        # POSITIVE_THRESHOLD and above only ever pick TRUSTPILOT or BBB
        for rating in range(POSITIVE_THRESHOLD, RATING_MAX + 1):
            # Run a few times since pick_platform is non-deterministic
            for _ in range(20):
                result = pick_platform("Phoenix", rating)
                assert result in (Platform.TRUSTPILOT, Platform.BBB)

    def test_threshold_boundary(self):
        assert pick_platform("Phoenix", POSITIVE_THRESHOLD) in (
            Platform.TRUSTPILOT, Platform.BBB,
        )
        assert pick_platform("Phoenix", POSITIVE_THRESHOLD - 1) == Platform.CX_QUEUE

    def test_distribution_is_approximately_50_50(self):
        """Over many picks, Trustpilot and BBB should each land roughly
        half the time. We use a wide tolerance band (35%–65%) so this
        doesn't flake under SystemRandom variance."""
        counts = {Platform.TRUSTPILOT: 0, Platform.BBB: 0}
        N = 2000
        for _ in range(N):
            p = pick_platform("Phoenix", 10)
            counts[p] += 1
        tp_share = counts[Platform.TRUSTPILOT] / N
        bbb_share = counts[Platform.BBB] / N
        assert 0.35 < tp_share < 0.65, f"trustpilot share off: {tp_share}"
        assert 0.35 < bbb_share < 0.65, f"bbb share off: {bbb_share}"

    def test_market_is_unused(self):
        """v1 doesn't consider market — the picker should behave the same
        for any market value (including empty / weird inputs)."""
        for market in ("Phoenix", "", "Some Made Up Market", "   "):
            for _ in range(20):
                p = pick_platform(market, 10)
                assert p in (Platform.TRUSTPILOT, Platform.BBB)


class TestReviewUrl:
    def test_trustpilot_url(self):
        u = review_url(Platform.TRUSTPILOT, "Phoenix", "snd_x9k2pq4mNv8R")
        assert "trustpilot.com/evaluate/opendoor.com" in u
        assert "utm_content=snd_x9k2pq4mNv8R" in u

    def test_bbb_url(self):
        u = review_url(Platform.BBB, "Phoenix", "snd_x9k2pq4mNv8R")
        assert "bbb.org" in u
        assert "opendoor" in u.lower()
        assert "leave-a-review" in u
        assert "utm_content=snd_x9k2pq4mNv8R" in u


class TestRecordSentiment:
    def test_negative_returns_cx_url(self):
        response, url = record_sentiment(
            send_id="snd_test", send_group_id="sg_test", rating=3, market="Phoenix"
        )
        assert response.routed_to == Platform.CX_QUEUE
        assert "feedback" in url

    def test_positive_returns_trustpilot_or_bbb_url_with_utm(self):
        response, url = record_sentiment(
            send_id="snd_test", send_group_id="sg_test", rating=9, market="Phoenix"
        )
        assert response.routed_to in (Platform.TRUSTPILOT, Platform.BBB)
        assert "utm_source=opendoor" in url
        assert "utm_content=snd_test" in url
        assert "utm_campaign=post_close_review" in url

    def test_bad_rating_raises(self):
        with pytest.raises(ValueError):
            record_sentiment(
                send_id="snd_test", send_group_id="sg_test", rating=0, market="Phoenix"
            )
        with pytest.raises(ValueError):
            record_sentiment(
                send_id="snd_test", send_group_id="sg_test", rating=11, market="Phoenix"
            )

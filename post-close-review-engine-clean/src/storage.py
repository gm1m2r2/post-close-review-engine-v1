"""Storage layer. Wraps Snowflake for production; in-memory for the demo.

The Storage abstract base lets the demo run end-to-end without a database
connection, and lets us test the pipeline with a fake. In production,
SnowflakeStorage is the concrete implementation.
"""
from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Optional

from .models import (
    Platform,
    ReviewPost,
    Send,
    SentimentResponse,
    Transaction,
)

log = logging.getLogger(__name__)


class Storage(ABC):
    """Abstract storage. Everything writes through here."""

    # --- Reads ---
    @abstractmethod
    def get_eligible_transactions(self, since: datetime, until: datetime) -> list[Transaction]: ...

    @abstractmethod
    def get_send(self, send_id: str) -> Optional[Send]: ...

    @abstractmethod
    def get_latest_sentiment_for_send(self, send_id: str) -> Optional[SentimentResponse]: ...

    @abstractmethod
    def is_suppressed(self, customer_id: str, channel: str) -> bool: ...

    @abstractmethod
    def has_been_sent(self, transaction_id: str, channel: str) -> bool:
        """Idempotency check. If we've already sent this transaction × channel,
        skip it. Prevents duplicate sends during retries or job overlaps."""

    # --- Writes ---
    @abstractmethod
    def put_send(self, send: Send) -> None: ...

    @abstractmethod
    def put_sentiment_response(self, resp: SentimentResponse) -> None: ...

    @abstractmethod
    def put_review_post(self, post: ReviewPost) -> None: ...

    @abstractmethod
    def put_dlq(self, transaction_id: Optional[str], stage: str, error: str, payload: dict) -> None: ...


# =============================================================================
# Production: Snowflake
# =============================================================================

class SnowflakeStorage(Storage):
    """Snowflake-backed storage. Uses the snowflake-connector-python library.

    Connection params come from env: SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER,
    SNOWFLAKE_PASSWORD, SNOWFLAKE_WAREHOUSE, SNOWFLAKE_DATABASE,
    SNOWFLAKE_ROLE. We expect the `review_engine` schema to already exist
    (see sql/001_initial_schema.sql).
    """

    def __init__(self):
        import os
        import snowflake.connector  # type: ignore
        self._conn = snowflake.connector.connect(
            account=os.environ["SNOWFLAKE_ACCOUNT"],
            user=os.environ["SNOWFLAKE_USER"],
            password=os.environ["SNOWFLAKE_PASSWORD"],
            warehouse=os.environ["SNOWFLAKE_WAREHOUSE"],
            database=os.environ["SNOWFLAKE_DATABASE"],
            schema="review_engine",
            role=os.environ.get("SNOWFLAKE_ROLE", "REVIEW_ENGINE_RW"),
        )

    def get_eligible_transactions(self, since, until):
        # Implementation omitted for brevity — issues a SELECT against
        # transactions_closed with the wait-window applied:
        #   WHERE close_date BETWEEN :since AND :until
        #   AND customer_id NOT IN (SELECT customer_id FROM suppression WHERE channel IN ('all', :channel))
        #   AND transaction_id NOT IN (SELECT transaction_id FROM sends WHERE sent_at IS NOT NULL)
        raise NotImplementedError("Wire this up when deploying to prod")

    def get_send(self, send_id):
        raise NotImplementedError

    def get_latest_sentiment_for_send(self, send_id):
        raise NotImplementedError

    def is_suppressed(self, customer_id, channel):
        raise NotImplementedError

    def has_been_sent(self, transaction_id, channel):
        raise NotImplementedError

    def put_send(self, send):
        raise NotImplementedError

    def put_sentiment_response(self, resp):
        raise NotImplementedError

    def put_review_post(self, post):
        raise NotImplementedError

    def put_dlq(self, transaction_id, stage, error, payload):
        raise NotImplementedError


# =============================================================================
# Demo / test: In-memory
# =============================================================================

class InMemoryStorage(Storage):
    """In-memory storage for the demo and tests.

    Persists nothing across runs. Includes a `snapshot()` method that dumps
    the entire state as JSON so the demo can write it to disk and the
    dashboard can read it back.
    """

    def __init__(self, transactions: Optional[list[Transaction]] = None):
        self._transactions: dict[str, Transaction] = {
            t.transaction_id: t for t in (transactions or [])
        }
        self._sends: dict[str, Send] = {}
        self._sentiment: dict[str, list[SentimentResponse]] = {}
        self._reviews: dict[tuple[str, Platform], ReviewPost] = {}
        self._dlq: list[dict] = []
        self._suppressed: set[tuple[str, str]] = set()
        self._sent_index: set[tuple[str, str]] = set()

    def get_eligible_transactions(self, since, until):
        return [
            t for t in self._transactions.values()
            if since.date() <= t.close_date <= until.date()
        ]

    def get_send(self, send_id):
        return self._sends.get(send_id)

    def get_latest_sentiment_for_send(self, send_id):
        responses = self._sentiment.get(send_id, [])
        return responses[-1] if responses else None

    def is_suppressed(self, customer_id, channel):
        return (customer_id, channel) in self._suppressed or (customer_id, "all") in self._suppressed

    def has_been_sent(self, transaction_id, channel):
        return (transaction_id, channel) in self._sent_index

    def put_send(self, send):
        # Mirror the Snowflake claim-based dedup: any existing sends row
        # blocks concurrent passes. First put_send writes the claim so the
        # second pass during the dispatch window will skip.
        self._sends[send.send_id] = send
        self._sent_index.add((send.transaction_id, send.channel.value))

    def put_sentiment_response(self, resp):
        self._sentiment.setdefault(resp.send_id, []).append(resp)

    def put_review_post(self, post):
        self._reviews[(post.post_id, post.platform)] = post

    def put_dlq(self, transaction_id, stage, error, payload):
        self._dlq.append({
            "transaction_id": transaction_id,
            "stage": stage,
            "error": error,
            "payload": payload,
            "failed_at": datetime.utcnow().isoformat(),
        })

    def snapshot(self) -> dict:
        return {
            "transactions": [
                {
                    "transaction_id": t.transaction_id,
                    "customer_id": t.customer_id,
                    "customer_first_name": t.customer_first_name,
                    "market": t.market,
                    "close_date": t.close_date.isoformat(),
                    "sale_price": t.sale_price,
                    "days_offer_to_close": t.days_offer_to_close,
                    "transaction_type": t.transaction_type.value,
                    "nps_at_close": t.nps_at_close,
                }
                for t in self._transactions.values()
            ],
            "sends": [s.to_row() for s in self._sends.values()],
            "sentiment_responses": [
                {
                    "response_id": r.response_id,
                    "send_id": r.send_id,
                    "send_group_id": r.send_group_id,
                    "rating": r.rating,
                    "captured_at": r.captured_at.isoformat(),
                    "routed_to": r.routed_to.value,
                }
                for responses in self._sentiment.values()
                for r in responses
            ],
            "review_posts": [
                {
                    "post_id": p.post_id,
                    "platform": p.platform.value,
                    "posted_at": p.posted_at.isoformat(),
                    "rating": p.rating,
                    "matched_send_id": p.matched_send_id,
                    "match_confidence": p.match_confidence,
                }
                for p in self._reviews.values()
            ],
            "dlq": self._dlq,
        }

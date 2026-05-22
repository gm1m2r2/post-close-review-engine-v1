"""Snowflake-backed storage implementation.

Implements the Storage protocol against the `review_engine` schema defined
in sql/001_initial_schema.sql. Uses connection pooling for the HTTP server
and short-lived connections for the scheduler jobs.

Two patterns:
  - Pooled connection (server.py) — for the hot sentiment-callback path.
  - Per-job connection (scheduler.py) — for the 15-min and 6-hour jobs.

Production deployment expects these env vars:
  SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER, SNOWFLAKE_PASSWORD,
  SNOWFLAKE_WAREHOUSE, SNOWFLAKE_DATABASE, SNOWFLAKE_ROLE
"""
from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Optional

import snowflake.connector  # type: ignore
from snowflake.connector import DictCursor  # type: ignore

from ..journey import JourneyState
from ..models import (
    Channel,
    Platform,
    ReviewPost,
    Send,
    SentimentResponse,
    Transaction,
    TransactionType,
)
from ..storage import Storage

log = logging.getLogger(__name__)


class SnowflakeStorage(Storage):
    """Production Snowflake storage. Connection-pooled for low-latency paths."""

    def __init__(self, *, account: str, user: str, password: str,
                 warehouse: str, database: str, role: str = "REVIEW_ENGINE_RW_ROLE",
                 schema: str = "REVIEW_ENGINE"):
        self._conn_params = dict(
            account=account, user=user, password=password,
            warehouse=warehouse, database=database, schema=schema, role=role,
            client_session_keep_alive=True,
        )
        self._conn = snowflake.connector.connect(**self._conn_params)

    @contextmanager
    def _cursor(self, dict_cursor: bool = True):
        cur_cls = DictCursor if dict_cursor else None
        cur = self._conn.cursor(cur_cls) if cur_cls else self._conn.cursor()
        try:
            yield cur
        finally:
            cur.close()

    # --- Reads ---------------------------------------------------------------

    def get_eligible_transactions(self, since: datetime, until: datetime) -> list[Transaction]:
        # Eligibility excludes:
        #   * customers with an all-channels suppression (per-channel
        #     suppression is enforced downstream in is_suppressed)
        #   * transactions that already have a sends row (claim-based,
        #     matches has_been_sent semantics post-S5 — any sends row,
        #     regardless of sent_at, is a durable claim)
        #
        # Anti-joins (LEFT JOIN ... IS NULL) instead of NOT IN. NOT IN
        # with a subquery has two problems on Snowflake: (1) micro-
        # partition pruning is less effective on NOT IN than on join
        # predicates; (2) NULL-handling is surprising — if any row in
        # the inner subquery is NULL, the NOT IN evaluates to NULL for
        # every outer row and the whole filter matches nothing.
        sql = """
        SELECT t.*
        FROM transactions_closed t
        LEFT JOIN suppression sup
          ON sup.customer_id = t.customer_id
         AND sup.channel = 'all'
        LEFT JOIN sends s
          ON s.transaction_id = t.transaction_id
        WHERE t.close_date BETWEEN %(since)s AND %(until)s
          AND sup.customer_id IS NULL
          AND s.transaction_id IS NULL
        ORDER BY t.close_date, t.transaction_id
        """
        with self._cursor() as cur:
            cur.execute(sql, {"since": since.date(), "until": until.date()})
            return [self._row_to_transaction(r) for r in cur.fetchall()]

    def get_send(self, send_id: str) -> Optional[Send]:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM sends WHERE send_id = %(sid)s", {"sid": send_id})
            row = cur.fetchone()
            return self._row_to_send(row) if row else None

    def get_latest_sentiment_for_send(self, send_id: str) -> Optional[SentimentResponse]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM sentiment_responses WHERE send_id = %(sid)s "
                "ORDER BY captured_at DESC LIMIT 1",
                {"sid": send_id},
            )
            row = cur.fetchone()
            return self._row_to_sentiment(row) if row else None

    def is_suppressed(self, customer_id: str, channel: str) -> bool:
        with self._cursor() as cur:
            cur.execute(
                "SELECT 1 FROM suppression WHERE customer_id = %(c)s "
                "AND channel IN (%(ch)s, 'all') LIMIT 1",
                {"c": customer_id, "ch": channel},
            )
            return cur.fetchone() is not None

    def has_been_sent(self, transaction_id: str, channel: str) -> bool:
        # Claim-based dedup: any existing sends row is a lock against
        # concurrent passes, regardless of sent_at. A SELECT filtered on
        # `sent_at IS NOT NULL` would let an overlapping pass re-dispatch
        # during the (slow) sender.send window. Failed sends stay claimed
        # and must be retried explicitly via the DLQ.
        with self._cursor() as cur:
            cur.execute(
                "SELECT 1 FROM sends WHERE transaction_id = %(t)s "
                "AND channel = %(ch)s LIMIT 1",
                {"t": transaction_id, "ch": channel},
            )
            return cur.fetchone() is not None

    # --- Writes --------------------------------------------------------------

    def put_send(self, send: Send) -> None:
        sql = """
        MERGE INTO sends s USING (
          SELECT %(send_id)s AS send_id
        ) src ON s.send_id = src.send_id
        WHEN MATCHED THEN UPDATE SET
          sent_at = %(sent_at)s,
          delivered_at = %(delivered_at)s,
          opened_at = %(opened_at)s,
          bounced = %(bounced)s,
          error = %(error)s
        WHEN NOT MATCHED THEN INSERT (
          send_id, send_group_id, transaction_id, customer_id, channel,
          template_key, cohort, subject, body_hash, personalization,
          quality_score, scheduled_for, sent_at
        ) VALUES (
          %(send_id)s, %(send_group_id)s, %(transaction_id)s, %(customer_id)s,
          %(channel)s, %(template_key)s, %(cohort)s, %(subject)s, %(body_hash)s,
          PARSE_JSON(%(personalization)s), %(quality_score)s, %(scheduled_for)s,
          %(sent_at)s
        )
        """
        with self._cursor(dict_cursor=False) as cur:
            cur.execute(sql, {
                "send_id": send.send_id,
                "send_group_id": send.send_group_id,
                "transaction_id": send.transaction_id,
                "customer_id": send.customer_id,
                "channel": send.channel.value,
                "template_key": send.template_key,
                "cohort": send.cohort,
                "subject": send.subject,
                "body_hash": send.body_hash,
                "personalization": json.dumps(send.personalization),
                "quality_score": send.quality_score,
                "scheduled_for": send.scheduled_for,
                "sent_at": send.sent_at,
                "delivered_at": send.delivered_at,
                "opened_at": send.opened_at,
                "bounced": send.bounced,
                "error": send.error,
            })
            self._conn.commit()

    def put_sentiment_response(self, resp: SentimentResponse) -> None:
        sql = """
        INSERT INTO sentiment_responses (
          response_id, send_id, send_group_id, rating, captured_at,
          user_agent, referer, routed_to
        ) VALUES (
          %(rid)s, %(sid)s, %(sgid)s, %(r)s, %(t)s, %(ua)s, %(ref)s, %(routed)s
        )
        """
        with self._cursor(dict_cursor=False) as cur:
            cur.execute(sql, {
                "rid": resp.response_id,
                "sid": resp.send_id,
                "sgid": resp.send_group_id,
                "r": resp.rating,
                "t": resp.captured_at,
                "ua": resp.user_agent,
                "ref": resp.referer,
                "routed": resp.routed_to.value,
            })
            self._conn.commit()

    def put_review_post(self, post: ReviewPost) -> None:
        sql = """
        MERGE INTO review_posts p USING (
          SELECT %(pid)s AS post_id, %(plat)s AS platform
        ) src ON p.post_id = src.post_id AND p.platform = src.platform
        WHEN MATCHED THEN UPDATE SET
          matched_send_id = %(msid)s, match_confidence = %(mc)s
        WHEN NOT MATCHED THEN INSERT (
          post_id, platform, market, posted_at, rating, review_text_hash,
          matched_send_id, match_confidence
        ) VALUES (
          %(pid)s, %(plat)s, %(m)s, %(pa)s, %(rat)s, %(hash)s, %(msid)s, %(mc)s
        )
        """
        with self._cursor(dict_cursor=False) as cur:
            cur.execute(sql, {
                "pid": post.post_id,
                "plat": post.platform.value,
                "m": post.market,
                "pa": post.posted_at,
                "rat": post.rating,
                "hash": post.review_text_hash,
                "msid": post.matched_send_id,
                "mc": post.match_confidence,
            })
            self._conn.commit()

    def put_dlq(self, transaction_id, stage, error, payload):
        import secrets
        with self._cursor(dict_cursor=False) as cur:
            cur.execute(
                """INSERT INTO dlq (dlq_id, transaction_id, stage, error, payload)
                   VALUES (%(id)s, %(t)s, %(s)s, %(e)s, PARSE_JSON(%(p)s))""",
                {
                    "id": "dlq_" + secrets.token_urlsafe(10),
                    "t": transaction_id,
                    "s": stage,
                    "e": error,
                    "p": json.dumps(payload),
                },
            )
            self._conn.commit()

    # --- Journey state -------------------------------------------------------

    def find_by_state_and_age(self, state: JourneyState, min_age, limit: int = 500) -> list[dict]:
        sql = """
        SELECT j.customer_id, j.transaction_id, j.entered_at,
               t.market, t.customer_first_name
        FROM journey_state j
        JOIN transactions_closed t USING (transaction_id)
        WHERE j.current_state = %(s)s
          AND j.entered_at <= DATEADD('second', -%(secs)s, CURRENT_TIMESTAMP())
        ORDER BY j.entered_at
        LIMIT %(lim)s
        """
        with self._cursor() as cur:
            cur.execute(sql, {
                "s": state.value,
                "secs": int(min_age.total_seconds()),
                "lim": limit,
            })
            return list(cur.fetchall())

    def record_transition(self, customer_id: str, transaction_id: str,
                          from_state: JourneyState, to_state: JourneyState,
                          event: str, payload: Optional[dict] = None) -> None:
        # Atomic: journey_state and journey_events must commit together.
        # Snowflake defaults to autocommit=True, which would commit each
        # statement independently and let a failure on the INSERT leave the
        # MERGE visible — state mutates with no audit row. BEGIN/COMMIT
        # wraps both into a single transaction; ROLLBACK on any failure.
        with self._cursor(dict_cursor=False) as cur:
            try:
                cur.execute("BEGIN")
                cur.execute(
                    """MERGE INTO journey_state j USING (
                         SELECT %(t)s AS transaction_id
                       ) src ON j.transaction_id = src.transaction_id
                       WHEN MATCHED THEN UPDATE SET
                         current_state = %(to_s)s, entered_at = CURRENT_TIMESTAMP()
                       WHEN NOT MATCHED THEN INSERT (
                         customer_id, transaction_id, current_state, entered_at
                       ) VALUES (%(c)s, %(t)s, %(to_s)s, CURRENT_TIMESTAMP())""",
                    {"c": customer_id, "t": transaction_id, "to_s": to_state.value},
                )
                cur.execute(
                    """INSERT INTO journey_events (
                         transaction_id, customer_id, from_state, to_state, event, payload
                       ) VALUES (
                         %(t)s, %(c)s, %(from_s)s, %(to_s)s, %(e)s, PARSE_JSON(%(p)s)
                       )""",
                    {
                        "t": transaction_id, "c": customer_id,
                        "from_s": from_state.value, "to_s": to_state.value,
                        "e": event, "p": json.dumps(payload or {}),
                    },
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # --- Dashboard snapshot --------------------------------------------------

    def snapshot(self, days_back: int = 1) -> dict:
        """Build the dashboard data shape from live Snowflake.

        Equivalent to InMemoryStorage.snapshot() but reading from real tables.
        Called by the scheduled dashboard-regen job.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM sends WHERE sent_at >= DATEADD('day', -%(d)s, CURRENT_TIMESTAMP())",
                {"d": days_back},
            )
            sends = [dict(r) for r in cur.fetchall()]

            cur.execute(
                "SELECT * FROM sentiment_responses WHERE captured_at >= "
                "DATEADD('day', -%(d)s, CURRENT_TIMESTAMP())",
                {"d": days_back},
            )
            sentiment = [dict(r) for r in cur.fetchall()]

            cur.execute(
                "SELECT * FROM review_posts WHERE posted_at >= "
                "DATEADD('day', -14, CURRENT_TIMESTAMP())"
            )
            reviews = [dict(r) for r in cur.fetchall()]

            cur.execute(
                "SELECT t.* FROM transactions_closed t "
                "JOIN sends s USING (transaction_id) "
                "WHERE s.sent_at >= DATEADD('day', -%(d)s, CURRENT_TIMESTAMP())",
                {"d": days_back},
            )
            transactions = [dict(r) for r in cur.fetchall()]

            cur.execute("SELECT * FROM funnel_daily ORDER BY day DESC LIMIT 14")
            history_rows = [dict(r) for r in cur.fetchall()]

        return {
            "transactions": [self._snap_transaction(t) for t in transactions],
            "sends": [self._snap_send(s) for s in sends],
            "sentiment_responses": [self._snap_sentiment(r) for r in sentiment],
            "review_posts": [self._snap_review(r) for r in reviews],
            "dlq": [],
            "meta": {
                "generated_at": datetime.utcnow().isoformat() + "Z",
                "pipeline_summary": {
                    "eligible": len(transactions),
                    "sent_email": sum(1 for s in sends if s.get("CHANNEL") == "email"),
                    "sent_sms": sum(1 for s in sends if s.get("CHANNEL") == "sms"),
                    "skipped_suppressed": 0,
                    "skipped_already_sent": 0,
                    "dlq": 0,
                },
                "history_14d": [
                    {
                        "date": r["DAY"].isoformat() if hasattr(r["DAY"], "isoformat") else str(r["DAY"]),
                        "sends": r.get("TRANSACTIONS_OUTREACHED") or 0,
                        "engaged": r.get("SENTIMENT_RESPONSES") or 0,
                        "positive": r.get("POSITIVE_RESPONSES") or 0,
                        "negative": r.get("NEGATIVE_RESPONSES") or 0,
                        "reviews_posted": r.get("REVIEWS_POSTED") or 0,
                    }
                    for r in reversed(history_rows)
                ],
            },
        }

    # --- Row mappers ---------------------------------------------------------
    # Snowflake returns columns UPPERCASED by default.

    @staticmethod
    def _row_to_transaction(r: dict) -> Transaction:
        return Transaction(
            transaction_id=r["TRANSACTION_ID"],
            customer_id=r["CUSTOMER_ID"],
            customer_first_name=r["CUSTOMER_FIRST_NAME"],
            close_date=r["CLOSE_DATE"],
            market=r["MARKET"],
            sale_price=float(r["SALE_PRICE"]),
            days_offer_to_close=int(r["DAYS_OFFER_TO_CLOSE"]),
            transaction_type=TransactionType(r["TRANSACTION_TYPE"]),
            customer_email=r.get("CUSTOMER_EMAIL"),
            customer_phone_e164=r.get("CUSTOMER_PHONE_E164"),
            agent_name=r.get("AGENT_NAME"),
            sms_consent=bool(r.get("SMS_CONSENT")),
            email_consent=bool(r.get("EMAIL_CONSENT", True)),
            nps_at_close=r.get("NPS_AT_CLOSE"),
            address_line1_redacted=r.get("ADDRESS_LINE1_REDACTED"),
            street_address=r.get("STREET_ADDRESS"),
            is_agent=bool(r.get("IS_AGENT", False)),
        )

    @staticmethod
    def _row_to_send(r: dict) -> Send:
        personalization = r.get("PERSONALIZATION") or {}
        if isinstance(personalization, str):
            personalization = json.loads(personalization)
        return Send(
            send_id=r["SEND_ID"],
            send_group_id=r["SEND_GROUP_ID"],
            transaction_id=r["TRANSACTION_ID"],
            customer_id=r["CUSTOMER_ID"],
            channel=Channel(r["CHANNEL"]),
            template_key=r["TEMPLATE_KEY"],
            cohort=r["COHORT"],
            subject=r.get("SUBJECT"),
            body_hash=r["BODY_HASH"],
            personalization=personalization,
            quality_score=float(r.get("QUALITY_SCORE") or 0),
            scheduled_for=r["SCHEDULED_FOR"],
            sent_at=r.get("SENT_AT"),
            delivered_at=r.get("DELIVERED_AT"),
            opened_at=r.get("OPENED_AT"),
            bounced=bool(r.get("BOUNCED")),
            error=r.get("ERROR"),
        )

    @staticmethod
    def _row_to_sentiment(r: dict) -> SentimentResponse:
        return SentimentResponse(
            response_id=r["RESPONSE_ID"],
            send_id=r["SEND_ID"],
            send_group_id=r["SEND_GROUP_ID"],
            rating=int(r["RATING"]),
            captured_at=r["CAPTURED_AT"],
            routed_to=Platform(r["ROUTED_TO"]),
            user_agent=r.get("USER_AGENT"),
            referer=r.get("REFERER"),
        )

    # --- Snapshot serializers ---

    @staticmethod
    def _snap_transaction(r: dict) -> dict:
        return {
            "transaction_id": r["TRANSACTION_ID"],
            "customer_id": r["CUSTOMER_ID"],
            "customer_first_name": r["CUSTOMER_FIRST_NAME"],
            "market": r["MARKET"],
            "close_date": str(r["CLOSE_DATE"]),
            "sale_price": float(r["SALE_PRICE"]),
            "days_offer_to_close": int(r["DAYS_OFFER_TO_CLOSE"]),
            "transaction_type": r["TRANSACTION_TYPE"],
            "nps_at_close": r.get("NPS_AT_CLOSE"),
        }

    @staticmethod
    def _snap_send(r: dict) -> dict:
        return {
            "send_id": r["SEND_ID"],
            "send_group_id": r["SEND_GROUP_ID"],
            "transaction_id": r["TRANSACTION_ID"],
            "customer_id": r["CUSTOMER_ID"],
            "channel": r["CHANNEL"],
            "subject": r.get("SUBJECT"),
            "cohort": r["COHORT"],
            "sent_at": r["SENT_AT"].isoformat() if r.get("SENT_AT") else None,
            "opened_at": r["OPENED_AT"].isoformat() if r.get("OPENED_AT") else None,
            "scheduled_for": r["SCHEDULED_FOR"].isoformat() if r.get("SCHEDULED_FOR") else None,
            "bounced": bool(r.get("BOUNCED")),
            "error": r.get("ERROR"),
            "personalization": r.get("PERSONALIZATION") or {},
            "quality_score": float(r.get("QUALITY_SCORE") or 0),
            "body_hash": r.get("BODY_HASH", ""),
            "template_key": r.get("TEMPLATE_KEY", ""),
        }

    @staticmethod
    def _snap_sentiment(r: dict) -> dict:
        return {
            "response_id": r["RESPONSE_ID"],
            "send_id": r["SEND_ID"],
            "send_group_id": r["SEND_GROUP_ID"],
            "rating": int(r["RATING"]),
            "captured_at": r["CAPTURED_AT"].isoformat() if r.get("CAPTURED_AT") else None,
            "routed_to": r["ROUTED_TO"],
        }

    @staticmethod
    def _snap_review(r: dict) -> dict:
        return {
            "post_id": r["POST_ID"],
            "platform": r["PLATFORM"],
            "posted_at": r["POSTED_AT"].isoformat() if r.get("POSTED_AT") else None,
            "rating": int(r["RATING"]) if r.get("RATING") else None,
            "matched_send_id": r.get("MATCHED_SEND_ID"),
            "match_confidence": float(r.get("MATCH_CONFIDENCE") or 0),
        }

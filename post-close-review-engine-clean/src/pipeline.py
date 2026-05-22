"""Pipeline orchestrator. Walks closed transactions and ships outreach.

Top-level run loop:

    for each eligible transaction:
        if suppressed: skip
        if already_sent: skip   # idempotency
        try:
            sender.send(...)      # fires iterable track event
            storage.put_send(send)
        except Exception as e:
            storage.put_dlq(...)   # retry next run

The pipeline is deliberately simple: synchronous, single-pass, idempotent.
It runs every 4 hours via cron/airflow (aligned with the upstream
DWH.ACQUISITION.ACQ_L2_FLIP_DETAILS refresh). Sub-minute latency isn't useful
here, the outreach is days after the close so we just need to not miss
transactions.

Email body copy lives entirely inside iterable's template now. Our pipeline
just emits the trigger event with identity + market + the 5 rating URLs;
iterable renders and sends.
"""
from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta
from typing import Optional

from .models import Channel, Send, Transaction
from .sender import SenderClient
from .storage import Storage

log = logging.getLogger(__name__)


class Pipeline:
    """Orchestrates eligibility check → fire iterable event → record."""

    def __init__(
        self,
        storage: Storage,
        sender: SenderClient,
        *,
        wait_window_days: int = 0,
        sms_followup_offset_hours: int = 48,
        enabled: bool = True,
        lookback_days: int = 7,
    ):
        """
        wait_window_days
            How long after close to delay firing the event/send.
            Default 0: fire on COE day. Iterable's journey owns the actual
            delay before the email lands. Marketing can a/b test the delay
            in iterable's ui without redeploying code.
            Set >0 only when running in the legacy direct-send mode where
            we want to hold sends back from the pipeline side.
        lookback_days
            How far back to scan for closes we haven't fired for yet.
            Default 7 days. Catches data lag in AX_LEADS (email/phone may
            populate hours-to-days after the close row appears) and any
            missed scheduler runs. Idempotency via `has_been_sent` prevents
            double-fires inside this window.
        """
        self.storage = storage
        self.sender = sender
        self.wait_window_days = wait_window_days
        self.sms_followup_offset_hours = sms_followup_offset_hours
        self.enabled = enabled
        self.lookback_days = lookback_days

    # ---- Public entrypoints ----

    def run_once(self, now: Optional[datetime] = None) -> dict:
        """Run one pipeline pass. Returns a summary of what happened.

        Window: any transaction that closed in the last `lookback_days`
        days that we haven't already fired a track event for. By default
        we fire on the close day itself; the iterable journey owns the
        wait-before-send. The lookback exists to handle AX_LEADS data
        lag (PII can populate hours-to-days after the close row appears)
        and missed scheduler runs. Idempotency via `has_been_sent` keeps
        us from double-firing inside the window.
        """
        if not self.enabled:
            log.warning("Pipeline disabled by config; not sending anything.")
            return {"enabled": False, "processed": 0}

        now = now or datetime.utcnow()
        # until_date defaults to today (fire on COE). wait_window_days > 0
        # only matters in legacy direct-send mode where we hold sends back.
        until_date = now.date() - timedelta(days=self.wait_window_days)
        since_date = until_date - timedelta(days=self.lookback_days)
        since = datetime.combine(since_date, datetime.min.time())
        until = datetime.combine(until_date, datetime.max.time())

        transactions = self.storage.get_eligible_transactions(since=since, until=until)
        log.info("Found %d eligible transactions for close_date in [%s, %s]",
                 len(transactions), since_date.isoformat(), until_date.isoformat())

        summary = {
            "enabled": True,
            "eligible": len(transactions),
            "sent_email": 0,
            "sent_sms": 0,
            "skipped_suppressed": 0,
            "skipped_already_sent": 0,
            "dlq": 0,
        }

        for t in transactions:
            try:
                self._process_transaction(t, summary, now)
            except Exception as e:  # noqa: BLE001
                log.exception("Pipeline failure on %s", t.transaction_id)
                self.storage.put_dlq(
                    t.transaction_id, "pipeline", str(e),
                    {"transaction": t.transaction_id},
                )
                summary["dlq"] += 1

        log.info("Pipeline summary: %s", summary)
        return summary

    # ---- Per-transaction work ----

    def _process_transaction(self, t: Transaction, summary: dict, now: datetime) -> None:
        send_group_id = "sg_" + secrets.token_urlsafe(10)

        # Email send (immediate)
        if t.has_email:
            self._maybe_send(t, Channel.EMAIL, send_group_id, summary, scheduled_for=now)

        # SMS send (scheduled 48h after email, only if we have phone + consent
        # AND the customer hasn't responded to email by then — but for v1 we
        # just queue it; consumer of the schedule checks the open before firing.)
        if t.has_sms:
            sms_when = now + timedelta(hours=self.sms_followup_offset_hours)
            self._maybe_send(t, Channel.SMS, send_group_id, summary, scheduled_for=sms_when)

    def _maybe_send(
        self,
        t: Transaction,
        channel: Channel,
        send_group_id: str,
        summary: dict,
        scheduled_for: datetime,
    ) -> None:
        if self.storage.is_suppressed(t.customer_id, channel.value):
            summary["skipped_suppressed"] += 1
            return
        if self.storage.has_been_sent(t.transaction_id, channel.value):
            summary["skipped_already_sent"] += 1
            return

        send_id = "snd_" + secrets.token_urlsafe(10)

        # Build the Send record. No body copy is rendered on our side: the
        # iterable template owns the email body. We pass identity + market
        # + close metadata + the 5 rating URLs (the latter are derived inside
        # iterable_events.py from send_id) and iterable does the rest.
        send = Send(
            send_id=send_id,
            send_group_id=send_group_id,
            transaction_id=t.transaction_id,
            customer_id=t.customer_id,
            channel=channel,
            template_key="initial",
            cohort=self._cohort_for(t),
            subject=None,
            body_hash="",
            personalization={
                "market": t.market,
                "transaction_type": t.transaction_type.value,
                "days_offer_to_close": t.days_offer_to_close,
                "customer_first_name": t.customer_first_name,
                "close_date": t.close_date.isoformat() if t.close_date else "",
                "is_agent": t.is_agent,
                "street_address": t.street_address or "",
            },
            quality_score=1.0,
            scheduled_for=scheduled_for,
            rendered_html=None,
            rendered_text=None,
        )
        self.storage.put_send(send)

        # Dispatch. The send row above acts as a durable claim — a concurrent
        # pipeline pass will see has_been_sent=True and skip, even while we
        # block here on a slow Iterable call. On failure, persist the error
        # and DLQ so the send can be retried explicitly; do NOT clear the
        # claim, or two passes can both re-dispatch on the next cycle.
        ok, err = self.sender.send(send, t.customer_email, t.customer_phone_e164)
        if not ok:
            log.error("Send failed for %s: %s", send_id, err)
            send.error = err
            self.storage.put_send(send)
            self.storage.put_dlq(
                t.transaction_id, "sender", err or "send returned not-ok",
                {"send_id": send_id, "channel": channel.value},
            )
            summary["dlq"] += 1
            return

        send.sent_at = datetime.utcnow()
        self.storage.put_send(send)
        if channel == Channel.EMAIL:
            summary["sent_email"] += 1
        else:
            summary["sent_sms"] += 1

    @staticmethod
    def _cohort_for(t: Transaction) -> str:
        """Derive a cohort tag from the transaction. Useful for A/B-ing later."""
        market_slug = t.market.lower().replace(" ", "_")
        return f"{t.transaction_type.value}__{market_slug}"

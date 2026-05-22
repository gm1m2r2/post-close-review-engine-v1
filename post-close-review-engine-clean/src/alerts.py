"""Slack alerting. Posts to #cx-review-alerts when a customer rates below
POSITIVE_THRESHOLD so the CX team can reach out fast.

Set SLACK_CX_WEBHOOK_URL in env (SLACK_OPS_WEBHOOK_URL for ops alerts).
Falls back to a no-op + local log in demo mode.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Optional
from urllib import request, error

log = logging.getLogger(__name__)


def cx_alert_for_negative(
    send_id: str,
    customer_id: str,
    transaction_id: str,
    rating: int,
    market: str,
) -> None:
    """Fire-and-forget Slack alert. Never raises — alerting failure shouldn't
    block the sentiment-callback hot path."""
    webhook = os.environ.get("SLACK_CX_WEBHOOK_URL")
    payload = {
        "text": (
            f":warning: Negative post-close rating in *{market}*\n"
            f"Customer rated *{rating}/10*. Reach out today if possible.\n"
            f"Transaction: `{transaction_id}` · Customer: `{customer_id}` · "
            f"Send: `{send_id}`\n"
            f"<https://opendoor-internal.com/cx/sends/{send_id}|Open in CX tool>"
        )
    }

    if not webhook:
        log.warning("SLACK_CX_WEBHOOK_URL not set; logging instead: %s", payload["text"])
        return

    try:
        req = request.Request(
            webhook,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with request.urlopen(req, timeout=5) as resp:
            resp.read()
    except (error.URLError, TimeoutError) as e:
        log.error("Slack alert failed: %s", e)


def ops_alert_quality_gate_rate_high(window_minutes: int, fail_rate: float) -> None:
    """Page on-call if quality gate fail rate exceeds threshold."""
    webhook = os.environ.get("SLACK_OPS_WEBHOOK_URL")
    msg = (
        f":rotating_light: Review engine quality-gate fail rate {fail_rate:.1%} "
        f"over last {window_minutes}m. Check DLQ and pause if needed."
    )
    if not webhook:
        log.error(msg)
        return
    try:
        req = request.Request(
            webhook,
            data=json.dumps({"text": msg}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with request.urlopen(req, timeout=5) as resp:
            resp.read()
    except Exception as e:  # noqa: BLE001
        log.error("Ops alert failed: %s", e)

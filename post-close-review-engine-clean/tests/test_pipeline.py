"""End-to-end pipeline test using in-memory storage.

The pipeline no longer renders email bodies (iterable's template owns that);
it just emits an event per eligible close. These tests cover eligibility,
idempotency, suppression, and that the Send record carries the right
personalization fields for iterable_events to construct its payload.
"""
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.models import Channel, Transaction, TransactionType
from src.pipeline import Pipeline
from src.sender import ConsoleSender
from src.storage import InMemoryStorage


@pytest.fixture
def transactions():
    return [
        Transaction(
            transaction_id="OD-2026-0042",
            customer_id="cu_maria_chen",
            customer_first_name="Maria",
            close_date=date(2026, 5, 14),
            market="Phoenix",
            sale_price=412500.00,
            days_offer_to_close=18,
            transaction_type=TransactionType.CASH_OFFER,
            customer_email="maria@example.com",
            customer_phone_e164="+16025550142",
            sms_consent=True,
        ),
        Transaction(
            transaction_id="OD-2026-0117",
            customer_id="cu_james_walker",
            customer_first_name="James",
            close_date=date(2026, 5, 14),
            market="Charlotte",
            sale_price=378000.00,
            days_offer_to_close=45,
            transaction_type=TransactionType.LIST_WITH_OPENDOOR,
            customer_email="james@example.com",
            sms_consent=False,  # email only
        ),
    ]


def test_pipeline_runs_clean(tmp_path, transactions):
    storage = InMemoryStorage(transactions=transactions)
    sender = ConsoleSender(out_dir=tmp_path)
    pipeline = Pipeline(storage=storage, sender=sender, wait_window_days=5)
    now = datetime(2026, 5, 19, 12, 0)
    summary = pipeline.run_once(now=now)
    assert summary["enabled"] is True
    assert summary["eligible"] == 2
    assert summary["sent_email"] == 2
    assert summary["sent_sms"] == 1  # only Maria has SMS consent
    assert summary["dlq"] == 0


def test_pipeline_is_idempotent(tmp_path, transactions):
    storage = InMemoryStorage(transactions=transactions)
    sender = ConsoleSender(out_dir=tmp_path)
    pipeline = Pipeline(storage=storage, sender=sender, wait_window_days=5)
    now = datetime(2026, 5, 19, 12, 0)
    summary1 = pipeline.run_once(now=now)
    summary2 = pipeline.run_once(now=now)
    assert summary2["skipped_already_sent"] == summary1["sent_email"] + summary1["sent_sms"]
    assert summary2["sent_email"] == 0
    assert summary2["sent_sms"] == 0


def test_pipeline_disabled_sends_nothing(tmp_path, transactions):
    storage = InMemoryStorage(transactions=transactions)
    sender = ConsoleSender(out_dir=tmp_path)
    pipeline = Pipeline(storage=storage, sender=sender, enabled=False)
    summary = pipeline.run_once(now=datetime(2026, 5, 19, 12, 0))
    assert summary["enabled"] is False
    assert summary.get("sent_email", 0) == 0


def test_suppression_skips_send(tmp_path, transactions):
    storage = InMemoryStorage(transactions=transactions)
    storage._suppressed.add(("cu_maria_chen", "email"))
    sender = ConsoleSender(out_dir=tmp_path)
    pipeline = Pipeline(storage=storage, sender=sender, wait_window_days=5)
    summary = pipeline.run_once(now=datetime(2026, 5, 19, 12, 0))
    assert summary["skipped_suppressed"] >= 1
    # Maria's email skipped, but James's email should still send
    assert summary["sent_email"] == 1


def test_send_carries_personalization_for_iterable(tmp_path, transactions):
    """Each Send needs customer_first_name, market, close_date,
    transaction_type so iterable_events.track_event can ship them into the
    event payload for the iterable template's merge fields."""
    storage = InMemoryStorage(transactions=transactions)
    sender = ConsoleSender(out_dir=tmp_path)
    pipeline = Pipeline(storage=storage, sender=sender, wait_window_days=5)
    pipeline.run_once(now=datetime(2026, 5, 19, 12, 0))

    maria_send = next(
        s for s in storage._sends.values()
        if s.transaction_id == "OD-2026-0042" and s.channel == Channel.EMAIL
    )
    p = maria_send.personalization
    assert p["customer_first_name"] == "Maria"
    assert p["market"] == "Phoenix"
    assert p["close_date"] == "2026-05-14"
    assert p["transaction_type"] == "cash_offer"
    # We no longer render the email body server-side
    assert maria_send.rendered_html is None
    assert maria_send.rendered_text is None

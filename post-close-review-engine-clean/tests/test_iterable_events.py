"""Smoke test for IterableEventsClient.

We don't actually hit iterable's API. We mock the http client and confirm:
  * the right URL + headers go out
  * the payload has the right shape (event name, dataFields keys)
  * the 5 rating URLs are all populated
  * an idempotency id is attached
"""
from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from src.integrations.iterable_events import (
    EVENT_POST_CLOSE_REVIEW_ELIGIBLE,
    IterableError,
    IterableEventsClient,
    IterableEventsConfig,
)
from src.models import Channel, Send


def _make_send(send_id: str = "snd_test_001") -> Send:
    return Send(
        send_id=send_id,
        send_group_id="grp_001",
        transaction_id="txn_001",
        customer_id="cu_001",
        channel=Channel.EMAIL,
        template_key="initial",
        cohort="cash_offer_phoenix",
        subject=None,
        body_hash="",
        personalization={
            "market": "Phoenix",
            "transaction_type": "cash_offer",
            "days_offer_to_close": 57,
            "customer_first_name": "Victor",
            "close_date": "2026-05-15",
            "is_agent": False,
            "street_address": "123 N Test St",
        },
        quality_score=1.0,
        scheduled_for=datetime(2026, 5, 20, 14, 0, 0),
        rendered_html=None,
        rendered_text=None,
    )


def _ok_response(status_code: int = 200, json_body=None) -> MagicMock:
    r = MagicMock()
    r.status_code = status_code
    r.content = b"{}"
    r.json.return_value = json_body or {"code": "Success", "msg": "ok"}
    r.text = "ok"
    return r


def test_track_event_posts_correct_payload():
    http = MagicMock()
    http.post.return_value = _ok_response()

    client = IterableEventsClient(
        IterableEventsConfig(api_key="x", webhook_token="t", sentiment_url_secret="s"),
        http=http,
    )
    send = _make_send()

    result = client.track_event(send, "victor@example-redacted.com")
    assert result == "snd_test_001"

    # Assert one call to /events/track
    assert http.post.call_count == 1
    url, kwargs = http.post.call_args[0][0], http.post.call_args.kwargs
    assert url.endswith("/api/events/track")

    payload = kwargs["json"]
    assert payload["eventName"] == EVENT_POST_CLOSE_REVIEW_ELIGIBLE
    assert payload["email"] == "victor@example-redacted.com"
    assert payload["id"] == "snd_test_001"  # idempotency

    fields = payload["dataFields"]
    assert fields["send_id"] == "snd_test_001"
    assert fields["customer_first_name"] == "Victor"
    assert fields["market"] == "Phoenix"
    assert fields["close_date"] == "2026-05-15"
    assert fields["transaction_type"] == "cash_offer"
    assert fields["is_agent"] is False
    assert fields["street_address"] == "123 N Test St"
    # Sanity: confirm we didn't accidentally re-include city/state/zip
    assert "," not in fields["street_address"]

    # Body copy is owned by the iterable template; we should NOT be shipping
    # paragraphs or subject in the event payload.
    assert "body_paragraph_1" not in fields
    assert "body_paragraph_2" not in fields
    assert "body_paragraph_3" not in fields
    assert "subject" not in fields

    # All 10 rating URLs present, unique, and HMAC-signed (S4)
    from src.sentiment import verify_rating_url
    for n in range(1, 11):
        key = f"rating_url_{n}"
        assert key in fields
        assert f"?r={n}" in fields[key]
        assert "snd_test_001" in fields[key]
        # Token should be present and verify against (send_id, n) with our secret
        url = fields[key]
        assert "&t=" in url, f"rating_url_{n} missing signature: {url}"
        token = url.rsplit("&t=", 1)[1]
        assert verify_rating_url("s", "snd_test_001", n, token)
    # And rating_url_11 should NOT exist (off-by-one guard)
    assert "rating_url_11" not in fields


def test_track_event_propagates_is_agent_true():
    """When the source flagged the customer as agent-involved, the event
    payload should carry is_agent=True so iterable can segment in the
    journey or in reports."""
    http = MagicMock()
    http.post.return_value = _ok_response()
    client = IterableEventsClient(
        IterableEventsConfig(api_key="x", webhook_token="t", sentiment_url_secret="s"),
        http=http,
    )
    send = _make_send()
    send.personalization["is_agent"] = True

    client.track_event(send, "agent@example-redacted.com")
    payload = http.post.call_args.kwargs["json"]
    assert payload["dataFields"]["is_agent"] is True


def test_track_event_rejects_sms_send():
    client = IterableEventsClient(
        IterableEventsConfig(api_key="x", webhook_token="t", sentiment_url_secret="s"),
        http=MagicMock(),
    )
    send = _make_send()
    send.channel = Channel.SMS

    with pytest.raises(IterableError, match="only handles email"):
        client.track_event(send, "victor@example-redacted.com")


def test_track_event_raises_on_4xx():
    http = MagicMock()
    bad = MagicMock()
    bad.status_code = 401
    bad.text = "unauthorized"
    http.post.return_value = bad

    client = IterableEventsClient(
        IterableEventsConfig(api_key="x", webhook_token="t", sentiment_url_secret="s"),
        http=http,
    )
    with pytest.raises(IterableError, match="401"):
        client.track_event(_make_send(), "victor@example-redacted.com")


def test_webhook_token_constant_time_check():
    client = IterableEventsClient(
        IterableEventsConfig(api_key="x", webhook_token="secret-token"),
        http=MagicMock(),
    )
    assert client.verify_webhook_token("secret-token") is True
    assert client.verify_webhook_token("wrong") is False
    assert client.verify_webhook_token("") is False


def test_parse_event_recovers_send_id_from_data_fields():
    client = IterableEventsClient(
        IterableEventsConfig(api_key="x", webhook_token="t", sentiment_url_secret="s"),
        http=MagicMock(),
    )
    payload = {
        "eventName": "emailDelivered",
        "email": "victor@example-redacted.com",
        "messageId": "iterable-msg-abc",
        "createdAt": 1700000000,
        "dataFields": {"send_id": "snd_test_001"},
        "id": "evt_123",
    }
    evt = client.parse_event(payload)
    assert evt is not None
    assert evt.event_type == "emailDelivered"
    assert evt.send_id == "snd_test_001"
    assert evt.iterable_message_id == "iterable-msg-abc"
    assert evt.journey_event == "email.delivered"

"""Domain models. Plain dataclasses, no ORM dependency."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import date, datetime
from enum import Enum
from typing import Any, Optional


class TransactionType(str, Enum):
    CASH_OFFER = "cash_offer"
    LIST_WITH_OPENDOOR = "list_with_opendoor"


class Channel(str, Enum):
    EMAIL = "email"
    SMS = "sms"


class Platform(str, Enum):
    """Where a sentiment-routed customer ends up.

    v1 routes positive responders 50/50 between Trustpilot and BBB.
    Negatives go to CX_QUEUE (Slack handoff, no public review ask).

    Historical: earlier versions also routed to Google Business Profile
    and Zillow with an inverse-frequency load balancer. Both were
    dropped — Google needs a per-market profile URL that's hard to
    maintain at scale, and Zillow's lender-profile review form is a
    poor fit for closed-transaction customers. Old sentiment rows in
    Snowflake may still reference these values, so readers should be
    permissive when parsing historical data even though the enum no
    longer emits them.
    """
    TRUSTPILOT = "trustpilot"
    BBB = "bbb"
    CX_QUEUE = "cx_queue"  # not a public platform — internal handoff target


@dataclass
class Transaction:
    """A closed Opendoor transaction eligible for review outreach."""
    transaction_id: str
    customer_id: str
    customer_first_name: str
    close_date: date
    market: str
    sale_price: float
    days_offer_to_close: int
    transaction_type: TransactionType
    customer_email: Optional[str] = None
    customer_phone_e164: Optional[str] = None
    agent_name: Optional[str] = None
    sms_consent: bool = False
    email_consent: bool = True
    nps_at_close: Optional[int] = None
    address_line1_redacted: Optional[str] = None
    # Street-only address of the closed property (e.g. "123 Main St" — no
    # city/state/zip). Shipped to iterable for personalization in the email
    # body ("thanks for closing on your home at {{street_address}}").
    # Sourced from DWH.DW.AX_ADDRESSES.STREET joined on address_token.
    street_address: Optional[str] = None
    # True if any AX_LEADS row for this flip came through an agent channel
    # (agent_request or agent_request_listed). Used for marketing segmentation
    # so we can analyze agent vs homeowner response rates post-hoc, even
    # though the email body is identical for both groups.
    is_agent: bool = False

    @property
    def has_email(self) -> bool:
        return bool(self.customer_email) and self.email_consent

    @property
    def has_sms(self) -> bool:
        return bool(self.customer_phone_e164) and self.sms_consent


@dataclass
class PersonalizedCopy:
    """Output of the personalization engine.

    For email: subject + three structured paragraphs (opening, middle, closer).
    A static branded template (render.py) wraps these — the LLM only produces
    the prose. Keeps brand consistent and reduces what the LLM can break.

    For SMS: a single body string (renderer substitutes the rating URL).
    """
    channel: Channel
    subject: Optional[str] = None
    opening: Optional[str] = None
    middle: Optional[str] = None
    closer: Optional[str] = None
    sms_body: Optional[str] = None
    quality_score: float = 0.0
    quality_notes: list[str] = field(default_factory=list)
    llm_model: str = ""
    llm_prompt_version: str = ""


@dataclass
class Send:
    """One outreach attempt."""
    send_id: str
    send_group_id: str
    transaction_id: str
    customer_id: str
    channel: Channel
    template_key: str
    cohort: str
    subject: Optional[str]
    body_hash: str
    personalization: dict[str, Any]
    quality_score: float
    scheduled_for: datetime
    sent_at: Optional[datetime] = None
    delivered_at: Optional[datetime] = None
    opened_at: Optional[datetime] = None
    bounced: bool = False
    error: Optional[str] = None
    # Final rendered bodies (post-template). Stored so we can replay exactly
    # what the customer saw.
    rendered_html: Optional[str] = None
    rendered_text: Optional[str] = None

    def to_row(self) -> dict[str, Any]:
        d = asdict(self)
        d["channel"] = self.channel.value
        for k in ("scheduled_for", "sent_at", "delivered_at", "opened_at"):
            if d.get(k):
                d[k] = d[k].isoformat()
        return d


@dataclass
class SentimentResponse:
    response_id: str
    send_id: str
    send_group_id: str
    rating: int  # 1..10
    captured_at: datetime
    routed_to: Platform
    user_agent: Optional[str] = None
    referer: Optional[str] = None

    @property
    def is_positive(self) -> bool:
        # Lazy import to avoid a circular dep with sentiment.py
        from .sentiment import POSITIVE_THRESHOLD
        return self.rating >= POSITIVE_THRESHOLD


@dataclass
class ReviewPost:
    """A review detected on a public platform."""
    post_id: str
    platform: Platform
    posted_at: datetime
    rating: Optional[int]
    market: Optional[str] = None
    review_text_hash: Optional[str] = None
    matched_send_id: Optional[str] = None
    match_confidence: float = 0.0

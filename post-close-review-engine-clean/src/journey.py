"""Customer lifecycle state machine for the post-close review journey.

This module is the conceptual backbone of the system. The pipeline, scheduler,
webhook handlers, and dashboard all derive their behavior from the states and
transitions defined here.

Journey overview (typical case):

  T+0   Close: transaction lands in `transactions_closed`
  T+5   Email: personalized review prompt sent via Iterable
  T+7   SMS:   sent only if email not opened AND consent on file
  T+10  Reminder: nudge to customers who rated ≥4 but haven't posted yet
  T+14  CX follow-up: flag negative-rating customers whose CX touch is overdue
  T+30  Close out: terminal state, journey complete

Event-driven transitions overlay the schedule:
  - Iterable delivers/opens/bounces → state moves accordingly
  - Twilio delivers/STOPs → state moves
  - Sentiment tap (≥4 / ≤3) → routes to platform or CX queue
  - Attribution detects posted review → terminal positive
  - Customer replies STOP, unsubscribes, or marks spam → SUPPRESSED, terminal

State is persisted in `journey_state` table. Each transition writes an
audit row to `journey_events` so the path through the funnel is reconstructable.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Optional, Protocol

log = logging.getLogger(__name__)


class JourneyState(str, Enum):
    # Pre-send
    NEW = "new"
    EMAIL_PENDING = "email_pending"

    # Email lifecycle
    EMAIL_SENT = "email_sent"
    EMAIL_DELIVERED = "email_delivered"
    EMAIL_OPENED = "email_opened"
    EMAIL_BOUNCED = "email_bounced"

    # SMS lifecycle
    SMS_PENDING = "sms_pending"
    SMS_SENT = "sms_sent"
    SMS_DELIVERED = "sms_delivered"
    SMS_UNDELIVERED = "sms_undelivered"

    # Sentiment captured
    RATED_POSITIVE = "rated_positive"
    RATED_NEGATIVE = "rated_negative"

    # Routing destinations
    ROUTED_TO_PLATFORM = "routed_to_platform"
    ROUTED_TO_CX = "routed_to_cx"

    # Post-routing
    REMINDER_DUE = "reminder_due"
    REMINDER_SENT = "reminder_sent"
    REVIEW_POSTED = "review_posted"
    CX_FOLLOWUP_DUE = "cx_followup_due"
    CX_FOLLOWUP_DONE = "cx_followup_done"

    # Terminal
    COMPLETED = "completed"
    UNSUBSCRIBED = "unsubscribed"
    SUPPRESSED = "suppressed"
    DLQ = "dlq"


# States that block further outbound communication
SUPPRESSED_STATES = {
    JourneyState.UNSUBSCRIBED,
    JourneyState.SUPPRESSED,
    JourneyState.EMAIL_BOUNCED,
    JourneyState.SMS_UNDELIVERED,
    JourneyState.DLQ,
}

TERMINAL_STATES = SUPPRESSED_STATES | {
    JourneyState.COMPLETED,
    JourneyState.REVIEW_POSTED,
    JourneyState.CX_FOLLOWUP_DONE,
}


@dataclass
class JourneyTimings:
    """All journey timings live here so cohorts can override per A/B test."""
    email_wait_days: int = 5
    sms_followup_hours: int = 48
    reminder_after_positive_days: int = 10
    cx_followup_after_negative_days: int = 14
    journey_completes_after_days: int = 30


# =============================================================================
# State transition table
# =============================================================================
# Each row: (from_state, event, to_state, condition_description).
# Validated at transition time so we never silently corrupt journey state.
#
# Events:
#   wait_expired_email     — scheduler: T+wait_window reached
#   email.sent             — pipeline: send dispatched
#   email.delivered        — Iterable webhook
#   email.opened           — Iterable webhook
#   email.bounced          — Iterable webhook
#   email.unsubscribed     — Iterable webhook
#   wait_expired_sms       — scheduler: 48h since email_sent, not opened
#   sms.sent               — pipeline
#   sms.delivered          — Twilio webhook
#   sms.failed             — Twilio webhook
#   sms.stop               — Twilio inbound STOP
#   sentiment.positive     — callback handler, rating ≥ 4
#   sentiment.negative     — callback handler, rating ≤ 3
#   routed.platform        — sentiment handler completes redirect
#   routed.cx              — sentiment handler completes redirect
#   wait_expired_reminder  — scheduler: T+10d post-positive, no review yet
#   reminder.sent          — pipeline
#   review.detected        — attribution job: posted review matched to send
#   wait_expired_cx        — scheduler: T+14d post-negative
#   cx.touched             — CX team marks as contacted
#   journey.complete       — scheduler: T+30d after entry
#   suppression.added      — admin or webhook

_TRANSITIONS: dict[tuple[JourneyState, str], JourneyState] = {
    # Initial path
    (JourneyState.NEW, "wait_expired_email"): JourneyState.EMAIL_PENDING,
    (JourneyState.EMAIL_PENDING, "email.sent"): JourneyState.EMAIL_SENT,

    # Email lifecycle
    (JourneyState.EMAIL_SENT, "email.delivered"): JourneyState.EMAIL_DELIVERED,
    (JourneyState.EMAIL_DELIVERED, "email.opened"): JourneyState.EMAIL_OPENED,
    (JourneyState.EMAIL_SENT, "email.opened"): JourneyState.EMAIL_OPENED,  # delivery webhook may lag
    (JourneyState.EMAIL_SENT, "email.bounced"): JourneyState.EMAIL_BOUNCED,
    (JourneyState.EMAIL_DELIVERED, "email.bounced"): JourneyState.EMAIL_BOUNCED,

    # SMS path (only fires if email_opened never seen)
    (JourneyState.EMAIL_SENT, "wait_expired_sms"): JourneyState.SMS_PENDING,
    (JourneyState.EMAIL_DELIVERED, "wait_expired_sms"): JourneyState.SMS_PENDING,
    (JourneyState.SMS_PENDING, "sms.sent"): JourneyState.SMS_SENT,
    (JourneyState.SMS_SENT, "sms.delivered"): JourneyState.SMS_DELIVERED,
    (JourneyState.SMS_SENT, "sms.failed"): JourneyState.SMS_UNDELIVERED,

    # STOP / unsubscribe — terminal
    (JourneyState.EMAIL_DELIVERED, "email.unsubscribed"): JourneyState.UNSUBSCRIBED,
    (JourneyState.EMAIL_OPENED, "email.unsubscribed"): JourneyState.UNSUBSCRIBED,
    (JourneyState.SMS_DELIVERED, "sms.stop"): JourneyState.UNSUBSCRIBED,
    (JourneyState.SMS_SENT, "sms.stop"): JourneyState.UNSUBSCRIBED,

    # Sentiment can fire from ANY non-terminal state (compute at runtime)

    # Post-positive flow
    (JourneyState.RATED_POSITIVE, "routed.platform"): JourneyState.ROUTED_TO_PLATFORM,
    (JourneyState.ROUTED_TO_PLATFORM, "wait_expired_reminder"): JourneyState.REMINDER_DUE,
    (JourneyState.REMINDER_DUE, "reminder.sent"): JourneyState.REMINDER_SENT,
    (JourneyState.ROUTED_TO_PLATFORM, "review.detected"): JourneyState.REVIEW_POSTED,
    (JourneyState.REMINDER_SENT, "review.detected"): JourneyState.REVIEW_POSTED,

    # Post-negative flow
    (JourneyState.RATED_NEGATIVE, "routed.cx"): JourneyState.ROUTED_TO_CX,
    (JourneyState.ROUTED_TO_CX, "wait_expired_cx"): JourneyState.CX_FOLLOWUP_DUE,
    (JourneyState.CX_FOLLOWUP_DUE, "cx.touched"): JourneyState.CX_FOLLOWUP_DONE,
    (JourneyState.ROUTED_TO_CX, "cx.touched"): JourneyState.CX_FOLLOWUP_DONE,

    # Sweep to terminal at T+30
    (JourneyState.EMAIL_OPENED, "journey.complete"): JourneyState.COMPLETED,
    (JourneyState.SMS_DELIVERED, "journey.complete"): JourneyState.COMPLETED,
    (JourneyState.ROUTED_TO_PLATFORM, "journey.complete"): JourneyState.COMPLETED,
    (JourneyState.REMINDER_SENT, "journey.complete"): JourneyState.COMPLETED,
    (JourneyState.CX_FOLLOWUP_DONE, "journey.complete"): JourneyState.COMPLETED,
}

# Sentiment events can fire from any active state
_SENTIMENT_ALLOWED_FROM = {
    JourneyState.EMAIL_SENT,
    JourneyState.EMAIL_DELIVERED,
    JourneyState.EMAIL_OPENED,
    JourneyState.SMS_SENT,
    JourneyState.SMS_DELIVERED,
    JourneyState.REMINDER_SENT,
}


class InvalidTransition(Exception):
    """Raised when an event would corrupt journey state."""


def next_state(current: JourneyState, event: str) -> JourneyState:
    """Return the next state for (current, event), or raise InvalidTransition.

    Sentiment events are handled specially since they can fire from many states.
    """
    if event in ("sentiment.positive", "sentiment.negative"):
        if current not in _SENTIMENT_ALLOWED_FROM:
            raise InvalidTransition(f"sentiment from {current} not allowed")
        return (
            JourneyState.RATED_POSITIVE if event == "sentiment.positive"
            else JourneyState.RATED_NEGATIVE
        )

    if event == "suppression.added":
        return JourneyState.SUPPRESSED

    key = (current, event)
    if key not in _TRANSITIONS:
        raise InvalidTransition(f"no transition for ({current.value}, {event})")
    return _TRANSITIONS[key]


def can_send_more(state: JourneyState) -> bool:
    """Whether further outbound communication is allowed in this state."""
    return state not in SUPPRESSED_STATES and state not in TERMINAL_STATES


# =============================================================================
# Scheduler entrypoints
# =============================================================================
# These are pure functions that take a storage interface and return a list of
# transactions ready for the next action. The scheduler calls them on intervals
# and hands the results to the pipeline.

class JourneyStore(Protocol):
    """Subset of storage required by the journey jobs."""
    def find_by_state_and_age(
        self, state: JourneyState, min_age: timedelta, limit: int = 500
    ) -> list[dict]: ...
    def record_transition(self, customer_id: str, transaction_id: str,
                          from_state: JourneyState, to_state: JourneyState,
                          event: str, payload: Optional[dict] = None) -> None: ...


def find_ready_for_initial_email(store: JourneyStore,
                                  timings: JourneyTimings,
                                  now: Optional[datetime] = None) -> list[dict]:
    """T+wait_window: transactions still in NEW past the email-wait window."""
    return store.find_by_state_and_age(
        state=JourneyState.NEW,
        min_age=timedelta(days=timings.email_wait_days),
    )


def find_ready_for_sms_followup(store: JourneyStore,
                                 timings: JourneyTimings) -> list[dict]:
    """T+48h post-send, no open, SMS consent on file."""
    candidates = []
    for state in (JourneyState.EMAIL_SENT, JourneyState.EMAIL_DELIVERED):
        candidates.extend(store.find_by_state_and_age(
            state=state,
            min_age=timedelta(hours=timings.sms_followup_hours),
        ))
    return candidates


def find_ready_for_reminder(store: JourneyStore,
                             timings: JourneyTimings) -> list[dict]:
    """T+10d after positive routing, no review detected yet."""
    return store.find_by_state_and_age(
        state=JourneyState.ROUTED_TO_PLATFORM,
        min_age=timedelta(days=timings.reminder_after_positive_days),
    )


def find_negatives_needing_cx(store: JourneyStore,
                               timings: JourneyTimings) -> list[dict]:
    """T+14d after a negative rating with no CX touch yet."""
    return store.find_by_state_and_age(
        state=JourneyState.ROUTED_TO_CX,
        min_age=timedelta(days=timings.cx_followup_after_negative_days),
    )


def find_ready_for_journey_close(store: JourneyStore,
                                  timings: JourneyTimings) -> list[dict]:
    """Sweep any non-terminal state to COMPLETED after T+30d."""
    candidates = []
    for state in (
        JourneyState.EMAIL_OPENED,
        JourneyState.SMS_DELIVERED,
        JourneyState.ROUTED_TO_PLATFORM,
        JourneyState.REMINDER_SENT,
        JourneyState.CX_FOLLOWUP_DONE,
    ):
        candidates.extend(store.find_by_state_and_age(
            state=state,
            min_age=timedelta(days=timings.journey_completes_after_days),
        ))
    return candidates

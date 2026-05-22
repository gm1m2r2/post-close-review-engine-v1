"""Scheduler. Runs the pipeline, attribution polls, journey sweeps, and
dashboard regeneration on intervals.

Uses APScheduler in a background process. Each job is wrapped in metrics
and structured logging so failures show up in /metrics and the log stream.

Run as: `python -m src.main scheduler`
"""
from __future__ import annotations

import signal
import sys
from datetime import datetime, timedelta
from pathlib import Path

from apscheduler.schedulers.blocking import BlockingScheduler  # type: ignore
from apscheduler.triggers.cron import CronTrigger  # type: ignore
from apscheduler.triggers.interval import IntervalTrigger  # type: ignore

from .attribution import run_attribution_pass
from .config import get_settings
from .integrations.snowflake_db import SnowflakeStorage
from .journey import JourneyTimings, find_ready_for_journey_close
from .observability import M, configure_logging, get_logger, metrics
from .pipeline import Pipeline

log = get_logger(__name__)


# Markets we currently operate in — used by attribution polling
MARKETS = [
    "Phoenix", "Charlotte", "Atlanta", "Dallas", "Tampa", "Denver",
    "Las Vegas", "Houston", "Raleigh", "San Antonio", "Nashville", "Orlando",
    # Add the rest as Opendoor expands. Or pull dynamically from Snowflake.
]


def build_pipeline() -> Pipeline:
    settings = get_settings()
    storage = SnowflakeStorage(
        account=settings.snowflake_account,
        user=settings.snowflake_user,
        password=settings.snowflake_password.get_secret_value(),
        warehouse=settings.snowflake_warehouse,
        database=settings.snowflake_database,
        role=settings.snowflake_role,
    )
    return Pipeline(
        storage=storage,
        sender=_build_sender(settings),
        wait_window_days=settings.wait_window_days,
        lookback_days=settings.pipeline_lookback_days,
        sms_followup_offset_hours=settings.sms_followup_offset_hours,
        enabled=settings.pipeline_enabled,
    )


def _build_sender(settings):
    """Build the channel-routing sender that talks to Iterable for email
    and Twilio for SMS. Returns a SenderClient-shaped object.

    Iterable can run in two modes (controlled by settings.iterable_use_events):
      * events mode (default, new): pipeline emits `post_close_review_eligible`
        track events; marketing's iterable journey listens and sends.
      * legacy mode: pipeline posts to /api/email/target with rendered HTML
        and a campaignId.

    Both modes share the same Twilio path for SMS.
    """
    from .integrations.twilio_sms import TwilioSmsClient, TwilioConfig
    from .models import Channel
    from .sender import SenderClient

    if settings.iterable_use_events:
        from .integrations.iterable_events import (
            IterableEventsClient, IterableEventsConfig,
        )
        iterable_client = IterableEventsClient(IterableEventsConfig(
            api_key=settings.iterable_api_key.get_secret_value(),
            webhook_token=settings.iterable_webhook_token.get_secret_value(),
            sentiment_url_secret=settings.sentiment_url_secret.get_secret_value(),
        ))
        send_fn = iterable_client.track_event
    else:
        from .integrations.iterable import IterableClient, IterableConfig
        iterable_client = IterableClient(IterableConfig(
            api_key=settings.iterable_api_key.get_secret_value(),
            campaign_id=settings.iterable_campaign_id,
            webhook_token=settings.iterable_webhook_token.get_secret_value(),
            from_address=settings.email_from_address,
            from_name=settings.email_from_name,
            reply_to=settings.email_reply_to,
        ))
        send_fn = iterable_client.send_transactional

    twilio = TwilioSmsClient(TwilioConfig(
        account_sid=settings.twilio_account_sid,
        auth_token=settings.twilio_auth_token.get_secret_value(),
        from_number=settings.twilio_from_number,
        messaging_service_sid=settings.twilio_messaging_service_sid,
        quiet_hours_start_hour=settings.sms_quiet_hours_start,
        quiet_hours_end_hour=settings.sms_quiet_hours_end,
    ))

    class RoutingSender(SenderClient):
        def send(self, send, recipient_email, recipient_phone):
            if send.channel == Channel.EMAIL:
                if not recipient_email:
                    return False, "no email"
                try:
                    send_fn(send, recipient_email)
                    return True, None
                except Exception as e:  # noqa: BLE001
                    return False, str(e)
            else:
                if not recipient_phone:
                    return False, "no phone"
                try:
                    twilio.send(send, recipient_phone)
                    return True, None
                except Exception as e:  # noqa: BLE001
                    return False, str(e)

    return RoutingSender()


# =============================================================================
# Jobs
# =============================================================================

def job_pipeline_pass() -> None:
    """Every 15m: ship outreach for transactions that just hit their wait window."""
    with metrics.timer(M.PIPELINE_RUN):
        try:
            pipeline = build_pipeline()
            summary = pipeline.run_once()
            log.info("scheduler.pipeline_pass", **summary)
        except Exception as e:  # noqa: BLE001
            log.exception("scheduler.pipeline_pass_failed", error=str(e))


def job_attribution_pass() -> None:
    """Every 6h: poll review platforms, match new posts back to sends."""
    settings = get_settings()
    storage = SnowflakeStorage(
        account=settings.snowflake_account,
        user=settings.snowflake_user,
        password=settings.snowflake_password.get_secret_value(),
        warehouse=settings.snowflake_warehouse,
        database=settings.snowflake_database,
        role=settings.snowflake_role,
    )
    try:
        summary = run_attribution_pass(storage, markets=MARKETS, lookback_days=14)
        log.info("scheduler.attribution_pass", **summary)
    except Exception as e:  # noqa: BLE001
        log.exception("scheduler.attribution_failed", error=str(e))


def job_journey_close() -> None:
    """Daily: sweep stuck journeys at T+30 to COMPLETED."""
    settings = get_settings()
    storage = SnowflakeStorage(
        account=settings.snowflake_account,
        user=settings.snowflake_user,
        password=settings.snowflake_password.get_secret_value(),
        warehouse=settings.snowflake_warehouse,
        database=settings.snowflake_database,
        role=settings.snowflake_role,
    )
    timings = JourneyTimings()
    candidates = find_ready_for_journey_close(storage, timings)
    log.info("scheduler.journey_close_sweep", candidates=len(candidates))
    from .journey import JourneyState, next_state, InvalidTransition
    for c in candidates:
        try:
            current = JourneyState(c["CURRENT_STATE"]) if "CURRENT_STATE" in c else JourneyState.EMAIL_OPENED
            new_state = next_state(current, "journey.complete")
            storage.record_transition(
                c["CUSTOMER_ID"], c["TRANSACTION_ID"],
                current, new_state, "journey.complete",
            )
        except InvalidTransition:
            pass


def job_dashboard_regen() -> None:
    """Every 15m: regenerate the dashboard HTML from Snowflake and upload."""
    settings = get_settings()
    storage = SnowflakeStorage(
        account=settings.snowflake_account,
        user=settings.snowflake_user,
        password=settings.snowflake_password.get_secret_value(),
        warehouse=settings.snowflake_warehouse,
        database=settings.snowflake_database,
        role=settings.snowflake_role,
    )
    snap = storage.snapshot()
    from .dashboard import render_dashboard
    html_str = render_dashboard(snap, sent_dir=Path("/var/review-engine/previews"))
    out = Path("/var/review-engine/dashboard.html")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_str, encoding="utf-8")
    log.info("scheduler.dashboard_regen", path=str(out))


# =============================================================================
# Bootstrap
# =============================================================================

def main() -> None:
    settings = get_settings()
    configure_logging(level=settings.log_level, json_output=settings.log_format == "json")
    log.info("scheduler.starting")

    scheduler = BlockingScheduler(timezone="UTC")

    # Pipeline every 4 hours (matches upstream ACQ_L2_FLIP_DETAILS airflow refresh)
    scheduler.add_job(
        job_pipeline_pass,
        IntervalTrigger(minutes=settings.cron_interval_minutes),
        id="pipeline_pass", max_instances=1, coalesce=True,
    )
    # Attribution every 6 hours
    scheduler.add_job(
        job_attribution_pass,
        IntervalTrigger(hours=6),
        id="attribution_pass", max_instances=1, coalesce=True,
    )
    # Journey close-out daily at 3am UTC
    scheduler.add_job(
        job_journey_close,
        CronTrigger(hour=3, minute=0),
        id="journey_close", max_instances=1, coalesce=True,
    )
    # Dashboard regenerates on the same cadence as the pipeline (matches
    # underlying data refresh; no point regenerating more often).
    scheduler.add_job(
        job_dashboard_regen,
        IntervalTrigger(minutes=settings.cron_interval_minutes),
        id="dashboard_regen", max_instances=1, coalesce=True,
    )

    # Graceful shutdown
    def _shutdown(signum, frame):
        log.info("scheduler.shutting_down")
        scheduler.shutdown(wait=False)
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    scheduler.start()


if __name__ == "__main__":
    main()

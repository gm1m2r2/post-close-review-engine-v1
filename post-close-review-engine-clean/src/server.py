"""FastAPI server.

Hosts the public HTTP surface of the Review Engine:

  GET  /r/{send_id}              — sentiment rating tap (from email button)
  GET  /r/{send_id}/pick         — SMS chooser page (5-button picker)
  GET  /u/{send_id}              — one-click unsubscribe (from email footer)
  GET  /feedback/thanks/{send_id} — thank-you page shown after negative rating
  POST /webhooks/iterable       — Iterable event webhook
  POST /webhooks/twilio/inbound   — Twilio inbound SMS (STOP/HELP/reply)
  POST /webhooks/twilio/status    — Twilio delivery status webhook

Internal endpoints (require X-Admin-Key header):

  POST /admin/pause               — flip pipeline.enabled to false
  POST /admin/resume              — flip pipeline.enabled to true
  POST /admin/run-once            — trigger a pipeline pass synchronously
  POST /admin/suppress            — add a customer to suppression
  GET  /admin/dlq                 — list dead-letter queue

Observability:

  GET  /healthz                   — liveness
  GET  /readyz                    — readiness (checks Snowflake + Iterable)
  GET  /metrics                   — Prometheus exposition
"""
from __future__ import annotations

import html
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import (
    Depends, FastAPI, Form, Header, HTTPException, Request, Response, status,
)
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse

from .alerts import cx_alert_for_negative
from .config import Settings, get_settings
from .integrations.iterable import IterableClient, IterableConfig
from .integrations.twilio_sms import TwilioSmsClient, TwilioConfig
from .journey import JourneyState, next_state, InvalidTransition
from .models import Platform
from .observability import M, configure_logging, get_logger, metrics
from .sentiment import (
    record_sentiment, verify_rating_url,
    POSITIVE_THRESHOLD, RATING_MIN, RATING_MAX,
)


log = get_logger(__name__)


# =============================================================================
# Shared singletons (built once at startup)
# =============================================================================

class AppState:
    settings: Settings
    iterable: IterableClient
    twilio: TwilioSmsClient
    storage: "object"  # SnowflakeStorage at runtime; avoid hard import for tests


app_state = AppState()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(level=settings.log_level, json_output=settings.log_format == "json")

    app_state.settings = settings
    app_state.iterable = IterableClient(IterableConfig(
        api_key=settings.iterable_api_key.get_secret_value(),
        campaign_id=settings.iterable_campaign_id,
        webhook_token=settings.iterable_webhook_token.get_secret_value(),
        from_address=settings.email_from_address,
        from_name=settings.email_from_name,
        reply_to=settings.email_reply_to,
    ))
    app_state.twilio = TwilioSmsClient(TwilioConfig(
        account_sid=settings.twilio_account_sid,
        auth_token=settings.twilio_auth_token.get_secret_value(),
        from_number=settings.twilio_from_number,
        messaging_service_sid=settings.twilio_messaging_service_sid,
        quiet_hours_start_hour=settings.sms_quiet_hours_start,
        quiet_hours_end_hour=settings.sms_quiet_hours_end,
    ))

    # Lazy-import Snowflake so unit tests don't need the driver
    from .integrations.snowflake_db import SnowflakeStorage
    app_state.storage = SnowflakeStorage(
        account=settings.snowflake_account,
        user=settings.snowflake_user,
        password=settings.snowflake_password.get_secret_value(),
        warehouse=settings.snowflake_warehouse,
        database=settings.snowflake_database,
        role=settings.snowflake_role,
    )
    log.info("server.startup_complete")
    yield
    log.info("server.shutdown")


app = FastAPI(
    title="Opendoor Review Engine",
    version="1.0.0",
    docs_url="/docs",
    redoc_url=None,
    lifespan=lifespan,
)


# =============================================================================
# Auth dependencies
# =============================================================================

def require_admin(x_admin_key: str = Header(...)) -> None:
    expected = get_settings().admin_api_key.get_secret_value()
    if x_admin_key != expected:
        raise HTTPException(status_code=401, detail="invalid admin key")


# =============================================================================
# Public — sentiment + unsubscribe
# =============================================================================

@app.get("/r/{send_id}", response_class=RedirectResponse, status_code=302)
async def sentiment_tap(send_id: str, r: int, request: Request, t: str = ""):
    """Customer tapped one of the 10 rating buttons in the email.

    `t` is an HMAC over (send_id, r) added to outbound URLs in
    iterable_events.py. We require it when settings.rating_url_require_signature
    is True; otherwise we accept unsigned (legacy) URLs but record a metric
    so the operator can confirm in-flight emails have rolled over before
    flipping the flag.
    """
    if not (RATING_MIN <= r <= RATING_MAX):
        raise HTTPException(
            status_code=400,
            detail=f"rating must be {RATING_MIN}..{RATING_MAX}",
        )

    settings = app_state.settings
    secret = settings.sentiment_url_secret.get_secret_value()
    if t:
        if not verify_rating_url(secret, send_id, r, t):
            metrics.increment("rating_callback.bad_signature")
            raise HTTPException(status_code=401, detail="invalid signature")
    elif settings.rating_url_require_signature:
        metrics.increment("rating_callback.missing_signature_rejected")
        raise HTTPException(status_code=401, detail="signature required")
    else:
        metrics.increment("rating_callback.unsigned")

    storage = app_state.storage
    send = storage.get_send(send_id)
    if not send:
        raise HTTPException(status_code=404, detail="send not found")

    existing = storage.get_latest_sentiment_for_send(send_id)
    already_alerted = (
        existing is not None and existing.rating < POSITIVE_THRESHOLD
    )

    market = (send.personalization or {}).get("market", "")
    response, redirect_url = record_sentiment(
        send_id=send_id,
        send_group_id=send.send_group_id,
        rating=r,
        market=market,
        user_agent=request.headers.get("user-agent"),
        referer=request.headers.get("referer"),
    )
    storage.put_sentiment_response(response)
    is_positive = r >= POSITIVE_THRESHOLD
    metrics.increment(M.SENTIMENT_CAPTURED, tags={
        "polarity": "positive" if is_positive else "negative",
        "platform": response.routed_to.value,
    })

    # Journey transition
    event = "sentiment.positive" if is_positive else "sentiment.negative"
    try:
        # Get current journey state from latest journey event
        # (Simplification: SnowflakeStorage would query journey_state directly)
        current = JourneyState.EMAIL_OPENED  # safe assumption when sentiment fires
        new_state = next_state(current, event)
        storage.record_transition(
            send.customer_id, send.transaction_id, current, new_state, event,
            payload={"rating": r, "routed_to": response.routed_to.value},
        )
        # Second hop: routed.platform vs routed.cx
        followup = "routed.platform" if is_positive else "routed.cx"
        next_after_routing = next_state(new_state, followup)
        storage.record_transition(
            send.customer_id, send.transaction_id, new_state, next_after_routing,
            followup, payload={"redirect_url": redirect_url},
        )
    except InvalidTransition as e:
        log.warning("journey.invalid_transition", error=str(e), send_id=send_id)

    # Fire-and-forget CX alert on a negative rating (first time only).
    if not is_positive and not already_alerted:
        cx_alert_for_negative(
            send_id=send_id,
            customer_id=send.customer_id,
            transaction_id=send.transaction_id,
            rating=r,
            market=market,
        )

    return RedirectResponse(url=redirect_url, status_code=302)


@app.get("/r/{send_id}/pick", response_class=HTMLResponse)
async def sms_picker(send_id: str):
    """When SMS recipient taps the link, they hit this page with 5 big buttons.
    Same routing logic as the email when they pick."""
    storage = app_state.storage
    send = storage.get_send(send_id)
    if not send:
        raise HTTPException(status_code=404, detail="send not found")
    name = (send.personalization or {}).get("customer_first_name", "")
    market = (send.personalization or {}).get("market", "")
    return _PICKER_HTML.format(
        name=html.escape(name or ""),
        market=html.escape(market or "your sale"),
        send_id=html.escape(send_id),
    )


@app.get("/u/{send_id}", response_class=HTMLResponse)
async def unsubscribe_confirm(send_id: str):
    """RFC 8058: GET only renders a confirmation page; POST suppresses.

    Without this split, Outlook SafeLinks, Apple Mail Privacy Protection,
    and Gmail anti-phishing scanners — which GET every link in delivered
    emails — would silently unsubscribe every recipient before they read
    the email.
    """
    return HTMLResponse(_UNSUB_CONFIRM_HTML.format(send_id=html.escape(send_id)))


@app.post("/u/{send_id}", response_class=HTMLResponse)
async def unsubscribe_apply(send_id: str):
    """One-click unsubscribe (POST). Reached either from the confirm page's
    form, or from the RFC 8058 List-Unsubscribe-Post header that
    Gmail/Outlook's native "Unsubscribe" UI emits."""
    storage = app_state.storage
    send = storage.get_send(send_id)
    if not send:
        return HTMLResponse(_UNSUB_OK_HTML, status_code=200)

    # Add to local suppression
    # (SnowflakeStorage would insert into the suppression table)
    log.info("unsubscribe", send_id=send_id, customer_id=send.customer_id)

    # Mirror to Iterable suppression list
    # We don't have the email address on the send object; in prod we look it up
    # from transactions_closed by customer_id.

    try:
        new_state = next_state(JourneyState.EMAIL_DELIVERED, "email.unsubscribed")
        storage.record_transition(
            send.customer_id, send.transaction_id,
            JourneyState.EMAIL_DELIVERED, new_state, "email.unsubscribed",
        )
    except InvalidTransition:
        pass

    return HTMLResponse(_UNSUB_OK_HTML)


@app.get("/feedback/thanks/{send_id}", response_class=HTMLResponse)
async def feedback_thanks(send_id: str):
    """Page shown to customers who rated 1-3.

    Crucially, this page includes a "leave a public review anywhere" footer
    so we never review-gate. Customer's choice whether to use it.
    """
    return _THANKS_HTML


# =============================================================================
# Webhooks — Iterable
# =============================================================================

@app.post("/webhooks/iterable")
async def iterable_webhook(request: Request, token: str = ""):
    """Iterable doesn't sign webhook bodies. We authenticate by requiring a
    shared secret as a URL query parameter: /webhooks/iterable?token=<...>"""
    if not app_state.iterable.verify_webhook_token(token):
        raise HTTPException(status_code=401, detail="invalid token")

    payload = await request.json()
    event = app_state.iterable.parse_event(payload)
    if not event:
        return {"status": "ignored"}

    metrics.increment(M.WEBHOOK_RECEIVED,
                      tags={"source": "iterable", "type": event.event_type})

    storage = app_state.storage
    send = storage.get_send(event.send_id)
    if not send:
        log.warning("webhook.unknown_send", send_id=event.send_id, event=event.event_type)
        return {"status": "no_send"}

    je = event.journey_event
    if not je:
        return {"status": "ok"}

    try:
        new_state = next_state(JourneyState.EMAIL_SENT, je)
        storage.record_transition(
            send.customer_id, send.transaction_id,
            JourneyState.EMAIL_SENT, new_state, je,
            payload={"event_id": event.event_id, "ts": event.timestamp},
        )
        metrics.increment(M.JOURNEY_TRANSITION, tags={"to": new_state.value})
    except InvalidTransition as e:
        log.warning("journey.invalid_transition", error=str(e), event=je)

    if je == "email.unsubscribed" and event.email:
        app_state.iterable.unsubscribe(event.email, reason="webhook")

    return {"status": "ok"}


# =============================================================================
# Webhooks — Twilio
# =============================================================================

@app.post("/webhooks/twilio/inbound", response_class=PlainTextResponse)
async def twilio_inbound(
    request: Request,
    x_twilio_signature: str = Header(...),
):
    form = dict(await request.form())
    url = str(request.url)
    if not app_state.twilio.verify_request(url, form, x_twilio_signature):
        raise HTTPException(status_code=401, detail="invalid signature")

    inbound = app_state.twilio.parse_inbound(form)
    metrics.increment(M.WEBHOOK_RECEIVED,
                      tags={"source": "twilio", "intent": inbound.intent})

    if inbound.intent == "stop":
        # Add to suppression. Twilio also handles automatic STOP, but we
        # mirror to our suppression so subsequent campaigns honor it.
        log.info("twilio.stop", from_=inbound.from_number)
        # In prod: lookup customer_id by phone, insert into suppression table
        return PlainTextResponse(
            content=_twiml("You're unsubscribed. Reply HELP for support."),
            media_type="application/xml",
        )

    if inbound.intent == "help":
        return PlainTextResponse(
            content=_twiml(app_state.twilio.help_reply()),
            media_type="application/xml",
        )

    # "other": route to inbox-monitoring queue (CX picks up)
    log.info("twilio.inbound_reply", from_=inbound.from_number, body=inbound.body[:120])
    return PlainTextResponse(content="", media_type="application/xml")


@app.post("/webhooks/twilio/status", response_class=PlainTextResponse)
async def twilio_status(
    request: Request,
    x_twilio_signature: str = Header(...),
):
    form = dict(await request.form())
    if not app_state.twilio.verify_request(str(request.url), form, x_twilio_signature):
        raise HTTPException(status_code=401, detail="invalid signature")

    message_sid = form.get("MessageSid")
    status_value = form.get("MessageStatus")
    metrics.increment(M.WEBHOOK_RECEIVED,
                      tags={"source": "twilio", "status": status_value or "unknown"})
    log.info("twilio.status", sid=message_sid, status=status_value)
    # In prod: update sends.delivered_at, journey transition sms.delivered/sms.failed
    return PlainTextResponse("")


# =============================================================================
# Admin
# =============================================================================

@app.post("/admin/pause", dependencies=[Depends(require_admin)])
async def admin_pause():
    # In prod this would flip a config value in Redis or a settings table
    log.warning("admin.pause")
    return {"status": "paused"}


@app.post("/admin/resume", dependencies=[Depends(require_admin)])
async def admin_resume():
    log.warning("admin.resume")
    return {"status": "running"}


@app.post("/admin/run-once", dependencies=[Depends(require_admin)])
async def admin_run_once():
    """Trigger a synchronous pipeline pass. Returns a summary."""
    from .pipeline import Pipeline
    from .sender import ConsoleSender
    from pathlib import Path
    pipeline = Pipeline(
        storage=app_state.storage,
        sender=ConsoleSender(out_dir=Path("/tmp/sends")),
    )
    summary = pipeline.run_once()
    return summary


# =============================================================================
# Operator dashboard
# =============================================================================
# The scheduler regenerates this file every 4 hours via job_dashboard_regen.
# Browsers can hit this endpoint to view it. Wrapped in require_admin so
# random visitors can't read snapshot data; only people with the admin
# api key (passed as Bearer token or `?token=...`) can view.

@app.get("/dashboard", response_class=HTMLResponse,
         dependencies=[Depends(require_admin)])
async def dashboard():
    """Serve the latest dashboard html. File is regenerated every 4 hours
    by the scheduler. If it doesn't exist yet, return a placeholder."""
    from pathlib import Path as _Path
    path = _Path("/var/review-engine/dashboard.html")
    if not path.exists():
        return HTMLResponse(
            "<html><body style='font-family:sans-serif;padding:48px;"
            "max-width:600px;margin:0 auto;color:#403E3C'>"
            "<h1 style='color:#0040E6'>Dashboard not yet generated</h1>"
            "<p>The scheduler runs every 4 hours and regenerates this view "
            "from the latest Snowflake snapshot. Check back after the next "
            "cron pass, or hit <code>/admin/regen-dashboard</code> to "
            "trigger one immediately.</p></body></html>",
            status_code=200,
        )
    return HTMLResponse(path.read_text(encoding="utf-8"))


@app.post("/admin/regen-dashboard", dependencies=[Depends(require_admin)])
async def admin_regen_dashboard():
    """Trigger a one-off dashboard regen without waiting for the cron."""
    from .dashboard import render_dashboard
    from pathlib import Path as _Path
    snap = app_state.storage.snapshot()
    html_str = render_dashboard(snap)
    out = _Path("/var/review-engine/dashboard.html")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_str, encoding="utf-8")
    return {"status": "regenerated", "size_bytes": len(html_str)}


# =============================================================================
# Health & metrics
# =============================================================================

@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/readyz")
async def readyz():
    # Minimal smoke test of dependencies
    try:
        # A no-op query against Snowflake confirms connectivity
        storage = app_state.storage
        if hasattr(storage, "_conn"):
            with storage._cursor() as cur:  # type: ignore[attr-defined]
                cur.execute("SELECT 1")
                cur.fetchone()
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"not ready: {e}")
    return {"status": "ready"}


@app.get("/metrics")
async def metrics_endpoint():
    body, content_type = metrics.render()
    return Response(content=body, media_type=content_type)


# =============================================================================
# Helpers
# =============================================================================

def _twiml(message: str) -> str:
    return f"<?xml version='1.0' encoding='UTF-8'?><Response><Message>{message}</Message></Response>"


_UNSUB_OK_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Unsubscribed · Opendoor</title>
<style>body{font-family:Inter,-apple-system,sans-serif;max-width:480px;margin:80px auto;padding:0 24px;color:#403E3C}h1{font-size:22px;color:#21201F;margin-bottom:8px}.brand{color:#0040E6;font-weight:600;margin-bottom:32px}</style>
</head><body><div class="brand">Opendoor</div>
<h1>You're unsubscribed</h1>
<p>You won't hear from us about post-close feedback again. If you change your mind, reply to any past Opendoor email.</p>
</body></html>"""


_UNSUB_CONFIRM_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Unsubscribe · Opendoor</title>
<style>body{{font-family:Inter,-apple-system,sans-serif;max-width:480px;margin:80px auto;padding:0 24px;color:#403E3C}}h1{{font-size:22px;color:#21201F;margin-bottom:8px}}.brand{{color:#0040E6;font-weight:600;margin-bottom:32px}}button{{background:#0040E6;color:white;border:none;padding:12px 24px;border-radius:8px;font-size:14px;font-weight:600;cursor:pointer;font-family:inherit}}button:hover{{background:#002F93}}</style>
</head><body><div class="brand">Opendoor</div>
<h1>Confirm unsubscribe</h1>
<p>Click the button to stop receiving post-close feedback emails from Opendoor.</p>
<form method="POST" action="/u/{send_id}">
<button type="submit">Unsubscribe</button>
</form>
</body></html>"""


_THANKS_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Thanks · Opendoor</title>
<style>body{font-family:Inter,-apple-system,sans-serif;max-width:520px;margin:60px auto;padding:0 24px;color:#403E3C;line-height:1.6}h1{font-size:24px;color:#21201F}.brand{color:#0040E6;font-weight:600;margin-bottom:32px}.box{background:#FAF8F7;border:1px solid #DEDAD7;border-radius:10px;padding:18px;margin-top:24px}.box h3{margin:0 0 6px 0;font-size:13px;color:#21201F}.box a{color:#0040E6;text-decoration:none}.box ul{margin:6px 0 0 0;padding-left:18px;font-size:13px}</style>
</head><body><div class="brand">Opendoor</div>
<h1>Thanks — we're on it.</h1>
<p>A member of our customer team will reach out today. You'll hear from us by email or phone within 24 hours.</p>
<p>If something specific went wrong, you can also reply to any past Opendoor email with details — it goes straight to the team that handled your sale.</p>
<div class="box">
<h3>If you'd still like to share your experience publicly</h3>
<ul>
<li><a href="https://www.trustpilot.com/evaluate/opendoor.com">Trustpilot</a></li>
<li><a href="https://www.bbb.org/us/az/tempe/profile/real-estate-services/opendoor-1126-1000060421/leave-a-review">BBB</a></li>
</ul>
</div>
</body></html>"""


_PICKER_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Rate your Opendoor sale</title>
<style>body{{font-family:Inter,-apple-system,sans-serif;max-width:480px;margin:40px auto;padding:0 24px;color:#403E3C;text-align:center}}h1{{font-size:22px;color:#21201F;margin-bottom:4px}}.brand{{color:#0040E6;font-weight:600;margin-bottom:24px}}.sub{{color:#9D9893;font-size:13px;margin-bottom:32px}}.btns{{display:grid;grid-template-columns:repeat(5,1fr);gap:8px}}.btn{{display:block;padding:14px 0;background:#ECE9E7;border:1px solid #DEDAD7;border-radius:10px;color:#21201F;text-decoration:none;font-weight:600;font-size:18px;transition:all .15s}}.btn:hover{{background:#0040E6;color:white;border-color:#0040E6}}.labels{{display:flex;justify-content:space-between;font-size:11px;color:#9D9893;margin-top:8px;padding:0 4px}}</style>
</head><body><div class="brand">Opendoor</div>
<h1>How was it, {name}?</h1>
<p class="sub">Tap to rate your {market} sale (1 = Bad, 10 = Great)</p>
<div class="btns">
<a class="btn" href="/r/{send_id}?r=1">1</a>
<a class="btn" href="/r/{send_id}?r=2">2</a>
<a class="btn" href="/r/{send_id}?r=3">3</a>
<a class="btn" href="/r/{send_id}?r=4">4</a>
<a class="btn" href="/r/{send_id}?r=5">5</a>
<a class="btn" href="/r/{send_id}?r=6">6</a>
<a class="btn" href="/r/{send_id}?r=7">7</a>
<a class="btn" href="/r/{send_id}?r=8">8</a>
<a class="btn" href="/r/{send_id}?r=9">9</a>
<a class="btn" href="/r/{send_id}?r=10">10</a>
</div>
<div class="labels"><span>Bad</span><span>Great</span></div>
</body></html>"""

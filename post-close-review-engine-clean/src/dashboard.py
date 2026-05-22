"""Generate the operator dashboard HTML from a snapshot.

A single self-contained HTML file. CSS bars for everything chart-shaped —
no external libraries, no canvas, no SVG line drawing. Renders reliably
in any browser, offline, opened locally or hosted.

Architecture:
  - Python takes the snapshot dict, computes per-row HTML strings
  - HTML template combines them; vanilla JS handles filter/search/preview
"""
from __future__ import annotations

import html
from pathlib import Path
from typing import Any


def _safe(s: Any) -> str:
    return html.escape(str(s) if s is not None else "")


def render_dashboard(snapshot: dict, sent_dir: Path = None) -> str:
    """Render the operator dashboard HTML.

    `sent_dir` is accepted for backwards compatibility with earlier callers
    but is unused now that iterable owns the email templates and we no
    longer store per-send html previews.
    """
    meta = snapshot.get("meta", {})
    sends = snapshot.get("sends", [])
    sentiment_responses = snapshot.get("sentiment_responses", [])
    review_posts = snapshot.get("review_posts", [])
    transactions = snapshot.get("transactions", [])

    sentiment_by_send = {r["send_id"]: r for r in sentiment_responses}
    txn_by_id = {t["transaction_id"]: t for t in transactions}

    from .sentiment import POSITIVE_THRESHOLD, RATING_MIN, RATING_MAX

    sent_email_today = sum(1 for s in sends if s["channel"] == "email" and s["sent_at"])
    sent_sms_today = sum(1 for s in sends if s["channel"] == "sms" and s["sent_at"])
    sentiment_count = len(sentiment_responses)
    positive_count = sum(1 for r in sentiment_responses if r["rating"] >= POSITIVE_THRESHOLD)
    negative_count = sum(1 for r in sentiment_responses if r["rating"] < POSITIVE_THRESHOLD)
    reviews_total = len(review_posts)
    reviews_matched = sum(
        1 for p in review_posts
        if p.get("matched_send_id") and (p.get("match_confidence") or 0) >= 0.6
    )
    attribution_rate = (reviews_matched / reviews_total * 100) if reviews_total else 0

    # ---- Sentiment distribution (CSS bars) ----
    rating_dist = {n: 0 for n in range(RATING_MIN, RATING_MAX + 1)}
    for r in sentiment_responses:
        rating_dist[r["rating"]] = rating_dist.get(r["rating"], 0) + 1
    no_response = max(sent_email_today - sentiment_count, 0)
    sentiment_max = max([*rating_dist.values(), no_response, 1])

    sentiment_rows = []
    sentiment_data = [
        (5, "5 — Great", "#007F5E"),
        (4, "4 — Good", "#0040E6"),
        (3, "3 — Okay", "#709AF1"),
        (2, "2 — Poor", "#E89B5A"),
        (1, "1 — Bad", "#C34143"),
    ]
    for rating, label, color in sentiment_data:
        v = rating_dist[rating]
        width = (v / sentiment_max * 100) if sentiment_max else 0
        sentiment_rows.append(
            f'<div class="bar-row">'
            f'<div class="bar-label"><span class="swatch" style="background:{color}"></span>{label}</div>'
            f'<div class="bar-wrap"><div class="bar" style="width:{width:.1f}%;background:{color}"></div></div>'
            f'<div class="bar-val">{v}</div>'
            f'</div>'
        )
    if no_response > 0:
        width = (no_response / sentiment_max * 100)
        sentiment_rows.append(
            f'<div class="bar-row">'
            f'<div class="bar-label"><span class="swatch" style="background:#ECE9E7;border:1px solid #DEDAD7"></span>No response</div>'
            f'<div class="bar-wrap"><div class="bar" style="width:{width:.1f}%;background:#ECE9E7"></div></div>'
            f'<div class="bar-val">{no_response}</div>'
            f'</div>'
        )

    # ---- Routing bars ----
    routing: dict[str, int] = {}
    for r in sentiment_responses:
        routing[r["routed_to"]] = routing.get(r["routed_to"], 0) + 1
    routing_total = max(sum(routing.values()), 1)
    routing_data = [
        ("trustpilot", "Trustpilot", "#0040E6"),
        ("bbb", "BBB", "#005DA8"),  # BBB official blue
        ("cx_queue", "CX queue", "#C34143"),
    ]
    routing_bars = []
    for key, label, color in routing_data:
        v = routing.get(key, 0)
        pct = (v / routing_total * 100) if routing_total else 0
        routing_bars.append(
            f'<div class="bar-row">'
            f'<div class="bar-label"><span class="swatch" style="background:{color}"></span>{label}</div>'
            f'<div class="bar-wrap"><div class="bar" style="width:{pct:.1f}%;background:{color}"></div></div>'
            f'<div class="bar-val">{v}</div>'
            f'</div>'
        )

    # ---- Reviews-by-platform bars ----
    rbp: dict[str, int] = {}
    for p in review_posts:
        rbp[p["platform"]] = rbp.get(p["platform"], 0) + 1
    rbp_total = max(sum(rbp.values()), 1)
    rbp_data = [
        ("trustpilot", "Trustpilot", "#0040E6"),
        ("bbb", "BBB", "#005DA8"),
    ]
    rbp_bars = []
    for key, label, color in rbp_data:
        v = rbp.get(key, 0)
        pct = (v / rbp_total * 100) if rbp_total else 0
        rbp_bars.append(
            f'<div class="bar-row">'
            f'<div class="bar-label"><span class="swatch" style="background:{color}"></span>{label}</div>'
            f'<div class="bar-wrap"><div class="bar" style="width:{pct:.1f}%;background:{color}"></div></div>'
            f'<div class="bar-val">{v}</div>'
            f'</div>'
        )

    # ---- Reviews-per-day line chart (last 30 days) -----------------------
    # Prefer history_30d; fall back to history_14d. Each entry has
    # `date` (ISO yyyy-mm-dd) and `reviews_posted` (int).
    history = meta.get("history_30d") or meta.get("history_14d") or []
    history = history[-30:]
    if history:
        max_reviews = max([h.get("reviews_posted", 0) for h in history] + [1])
        n = len(history)
        # SVG canvas: 600x180 viewBox. 10px padding on sides, 30px bottom.
        chart_w, chart_h = 600, 180
        x_pad, y_top, y_bottom = 10, 12, 150  # data area: y_top..y_bottom
        pts = []
        for i, h in enumerate(history):
            xf = i / max(n - 1, 1)
            x = x_pad + xf * (chart_w - 2 * x_pad)
            val = h.get("reviews_posted", 0)
            y = y_bottom - (val / max_reviews) * (y_bottom - y_top)
            pts.append((x, y, val, h.get("date", "")))
        polyline_pts = " ".join(f"{x:.1f},{y:.1f}" for x, y, _, _ in pts)
        # Area fill under the line
        area_pts = (
            f"{pts[0][0]:.1f},{y_bottom} "
            + " ".join(f"{x:.1f},{y:.1f}" for x, y, _, _ in pts)
            + f" {pts[-1][0]:.1f},{y_bottom}"
        )
        dots = "".join(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.5" fill="#0040E6"/>'
            for x, y, _, _ in pts
        )
        # Y-axis ticks at 0, mid, max
        y_ticks = ""
        for val in (0, max_reviews // 2, max_reviews):
            y = y_bottom - (val / max_reviews) * (y_bottom - y_top)
            y_ticks += (
                f'<line x1="{x_pad}" y1="{y:.1f}" x2="{chart_w - x_pad}" y2="{y:.1f}" '
                f'stroke="#ECE9E7" stroke-width="1"/>'
                f'<text x="{x_pad - 4}" y="{y + 3:.1f}" text-anchor="end" font-size="10" fill="#9D9893">{val}</text>'
            )
        # X-axis labels every ~7 days
        x_labels = ""
        step = max(1, n // 5)
        for idx in range(0, n, step):
            x, _, _, d = pts[idx]
            label = d[5:] if len(d) >= 10 else d  # MM-DD
            x_labels += (
                f'<text x="{x:.1f}" y="170" text-anchor="middle" font-size="10" fill="#9D9893">{label}</text>'
            )

        line_chart_svg = (
            f'<svg viewBox="0 0 {chart_w} {chart_h}" preserveAspectRatio="xMidYMid meet" '
            f'style="width:100%;height:auto;display:block">'
            f'{y_ticks}'
            f'<polyline points="{area_pts}" fill="#0040E6" fill-opacity="0.08" stroke="none"/>'
            f'<polyline points="{polyline_pts}" fill="none" stroke="#0040E6" '
            f'stroke-width="2" stroke-linejoin="round" stroke-linecap="round" '
            f'vector-effect="non-scaling-stroke"/>'
            f'{dots}'
            f'{x_labels}'
            f'</svg>'
        )
        line_chart_caption = (
            f"<strong>{sum(h.get('reviews_posted', 0) for h in history)}</strong> "
            f"reviews posted over the last {n} days"
        )
    else:
        line_chart_svg = '<p class="legend-note" style="padding:24px 0">No review history yet.</p>'
        line_chart_caption = ""

    # ---- Weekly positive/negative pies (last 4 weeks) --------------------
    from datetime import datetime as _dt_pie, timedelta as _td_pie, date as _date_pie
    try:
        ref_date = _dt_pie.fromisoformat(meta.get("generated_at", "").replace("Z", "")).date()
    except Exception:
        ref_date = _date_pie.today()

    weeks = []
    for w in range(3, -1, -1):  # 3 weeks ago, ..., this week
        end = ref_date - _td_pie(days=w * 7)
        start = end - _td_pie(days=6)
        weeks.append({"start": start, "end": end, "pos": 0, "neg": 0})

    for r in sentiment_responses:
        try:
            captured = _dt_pie.fromisoformat(str(r["captured_at"]).replace("Z", "")).date()
        except Exception:
            continue
        for wk in weeks:
            if wk["start"] <= captured <= wk["end"]:
                if r["rating"] >= POSITIVE_THRESHOLD:
                    wk["pos"] += 1
                else:
                    wk["neg"] += 1
                break

    pie_cells = []
    for wk in weeks:
        total = wk["pos"] + wk["neg"]
        pos_pct = (wk["pos"] / total * 100) if total else 0
        label_end = wk["end"].strftime("%b %-d")
        label_start = wk["start"].strftime("%b %-d")
        if total == 0:
            # Empty state: a single neutral grey ring, no red/blue.
            inner = (
                '<circle cx="18" cy="18" r="15.91549" fill="transparent" '
                'stroke="#ECE9E7" stroke-width="4"/>'
            )
            pct_text = '<text x="18" y="20.5" text-anchor="middle" font-size="6.5" fill="#9D9893">no data</text>'
        else:
            # Red base ring = negative; blue arc on top = positive.
            inner = (
                '<circle cx="18" cy="18" r="15.91549" fill="transparent" '
                'stroke="#C34143" stroke-width="4"/>'
                f'<circle cx="18" cy="18" r="15.91549" fill="transparent" '
                f'stroke="#0040E6" stroke-width="4" '
                f'stroke-dasharray="{pos_pct:.2f} {100 - pos_pct:.2f}" '
                f'stroke-dashoffset="25" '
                f'transform="rotate(-90 18 18)" stroke-linecap="butt"/>'
            )
            pct_text = (
                f'<text x="18" y="20.5" text-anchor="middle" font-size="7.5" '
                f'fill="#21201F" font-weight="600">{pos_pct:.0f}%</text>'
            )
        pie_cells.append(
            f'<div class="pie-cell">'
            f'<svg viewBox="0 0 36 36" style="width:100%;max-width:130px;height:auto;display:block;margin:0 auto">'
            f'{inner}{pct_text}</svg>'
            f'<div class="pie-week">Week of {label_start}</div>'
            f'<div class="pie-stats"><span style="color:#0040E6">{wk["pos"]} pos</span>'
            f' · <span style="color:#C34143">{wk["neg"]} neg</span></div>'
            f'</div>'
        )
    pies_html = "".join(pie_cells)

    # ---- Funnel ----
    funnel_steps = [
        ("Outreached", sent_email_today),
        ("Engaged", sentiment_count),
        (f"Positive (≥{POSITIVE_THRESHOLD})", positive_count),
        ("Reviews posted", reviews_total),
    ]
    funnel_max = max((v for _, v in funnel_steps), default=1)
    funnel_rows = []
    for label, val in funnel_steps:
        width_pct = (val / funnel_max * 100) if funnel_max else 0
        conv_pct = (val / sent_email_today * 100) if sent_email_today else 0
        funnel_rows.append(
            f'<div class="funnel-row">'
            f'<div class="funnel-label">{label}</div>'
            f'<div class="funnel-bar-wrap">'
            f'<div class="funnel-bar" style="width:{width_pct:.1f}%">'
            f'{f"<span>{val}</span>" if val > 0 and width_pct > 14 else ""}'
            f'</div></div>'
            f'<div class="funnel-val">{val}<span class="funnel-pct"> {conv_pct:.0f}%</span></div>'
            f'</div>'
        )

    # ---- Send rows ----
    email_sends = [s for s in sends if s["channel"] == "email" and s.get("sent_at")]
    email_sends.sort(key=lambda s: s.get("sent_at") or "", reverse=True)

    send_rows = []
    counts = {"all": 0, "positive": 0, "negative": 0, "awaiting": 0}
    for s in email_sends:
        sid = s["send_id"]
        txn = txn_by_id.get(s["transaction_id"], {})
        sentiment = sentiment_by_send.get(sid)

        if sentiment:
            rating = sentiment["rating"]
            if rating >= POSITIVE_THRESHOLD:
                status_key, pill_cls = "positive", "pill-positive"
            else:
                status_key, pill_cls = "negative", "pill-negative"
            status_label = f"Rated {rating} → {sentiment['routed_to'].replace('_', ' ')}"
        else:
            rating = None
            status_key, pill_cls = "awaiting", "pill-awaiting"
            status_label = "Awaiting response"

        counts["all"] += 1
        counts[status_key] += 1

        stars_html = (
            "".join(
                f'<span style="color:{"#0040E6" if i < rating else "#DEDAD7"}">★</span>'
                for i in range(5)
            )
            if rating
            else '<span style="color:#9D9893;font-size:11px">—</span>'
        )

        # Compute timing: how long ago we sent, how long ago they closed
        from datetime import datetime as _dt
        sent_at_str = s.get("sent_at") or ""
        sent_ago = ""
        close_ago = ""
        close_date_str = txn.get("close_date", "")
        try:
            sent_dt = _dt.fromisoformat(sent_at_str.replace("Z", ""))
            generated_at_str = meta.get("generated_at", "").replace("Z", "")
            ref = _dt.fromisoformat(generated_at_str) if generated_at_str else _dt.utcnow()
            delta_h = max(0, int((ref - sent_dt).total_seconds() // 3600))
            if delta_h < 1:
                sent_ago = "just now"
            elif delta_h < 24:
                sent_ago = f"{delta_h}h ago"
            else:
                sent_ago = f"{delta_h // 24}d ago"
        except Exception:
            sent_ago = ""

        offer_label = ""
        try:
            close_dt = _dt.fromisoformat(close_date_str)
            ref_date = _dt.fromisoformat(meta.get("generated_at", "").replace("Z", "")).date()
            days_since_close = (ref_date - close_dt.date()).days
            if days_since_close == 0:
                close_ago = "closed today"
            elif days_since_close == 1:
                close_ago = "closed 1d ago"
            else:
                close_ago = f"closed {days_since_close}d ago"
            # Compute offer-received date from close_date - days_offer_to_close
            from datetime import timedelta as _td
            d2c = int(txn.get("days_offer_to_close") or 0)
            if d2c:
                offer_dt = close_dt.date() - _td(days=d2c)
                offer_label = f"offer {offer_dt.strftime('%b %-d')}"
        except Exception:
            close_ago = f"close {close_date_str}" if close_date_str else ""

        search_blob = " ".join(filter(None, [
            txn.get("customer_first_name"),
            txn.get("market"),
            s.get("subject"),
            txn.get("transaction_type"),
        ])).lower()

        send_rows.append(
            f'<tr class="send-row" data-filter="{status_key}" data-search="{_safe(search_blob)}">'
            f'<td><code style="color:#9D9893;font-size:11px">{_safe(sid[:14])}…</code>'
            f'<div style="color:#9D9893;font-size:11px;margin-top:4px">sent {_safe(sent_ago)}</div>'
            f'</td>'
            f'<td>'
            f'<div class="customer-name">{_safe(txn.get("customer_first_name", "?"))}</div>'
            f'<div class="customer-meta">{_safe(txn.get("market", ""))} · {_safe((txn.get("transaction_type") or "").replace("_", " "))}</div>'
            f'<div class="customer-meta" style="color:#0040E6">{_safe(offer_label)} → {_safe(close_ago)} · {_safe(txn.get("days_offer_to_close", "?"))}d to close</div>'
            f'</td>'
            f'<td><span class="pill {pill_cls}"><span class="dot"></span>{_safe(status_label)}</span></td>'
            f'<td class="stars">{stars_html}</td>'
            f'</tr>'
        )

    # ---- Queued for outreach: closed but not yet emailed (within wait window) ----
    sent_txn_ids = {s["transaction_id"] for s in sends if s.get("sent_at")}
    queued_rows = []
    try:
        from datetime import datetime as _dt
        ref_date = _dt.fromisoformat(meta.get("generated_at", "").replace("Z", "")).date()
    except Exception:
        from datetime import date as _date
        ref_date = _date.today()

    queued_txns = []
    for t in transactions:
        if t["transaction_id"] in sent_txn_ids:
            continue
        try:
            from datetime import datetime as _dt
            cd = _dt.fromisoformat(str(t["close_date"])).date()
        except Exception:
            continue
        days_since = (ref_date - cd).days
        if 0 <= days_since < 5:  # in wait window (5-day default)
            queued_txns.append((t, days_since))

    queued_txns.sort(key=lambda x: x[1])
    for t, days_since in queued_txns:
        days_until_send = 5 - days_since
        eta_label = "tomorrow" if days_until_send == 1 else f"in {days_until_send} days"
        closed_label = "today" if days_since == 0 else (
            "1d ago" if days_since == 1 else f"{days_since}d ago"
        )
        offer_q_label = ""
        try:
            from datetime import datetime as _dt2, timedelta as _td2
            cd2 = _dt2.fromisoformat(str(t["close_date"])).date()
            d2c2 = int(t.get("days_offer_to_close") or 0)
            if d2c2:
                offer_q_label = (cd2 - _td2(days=d2c2)).strftime("%b %-d")
        except Exception:
            offer_q_label = ""
        offer_html = (
            f'<div class="customer-meta" style="color:#0040E6">offer {offer_q_label} · '
            f'{t.get("days_offer_to_close", "?")}d to close</div>'
            if offer_q_label else ""
        )
        queued_rows.append(
            f'<tr>'
            f'<td><div class="customer-name">{_safe(t.get("customer_first_name", "?"))}</div>'
            f'<div class="customer-meta">{_safe(t.get("market", ""))} · {_safe((t.get("transaction_type") or "").replace("_", " "))}</div>'
            f'{offer_html}</td>'
            f'<td><span style="color:#0040E6;font-weight:500">closed {closed_label}</span></td>'
            f'<td><span class="pill pill-awaiting"><span class="dot"></span>Sends {eta_label}</span></td>'
            f'</tr>'
        )

    queued_html = ""
    if queued_rows:
        queued_html = (
            '<section class="card" style="margin-bottom:20px">'
            '<div class="card-header"><h2>Queued for outreach</h2>'
            f'<span class="sub">{len(queued_rows)} closes in the 5-day wait window</span></div>'
            '<table class="data-table">'
            '<thead><tr><th>Customer</th><th>Close date</th><th>Sends in</th></tr></thead>'
            f'<tbody>{"".join(queued_rows)}</tbody></table>'
            '<p class="legend-note">These customers closed recently but are still in the 5-day wait window. '
            'The pipeline will personalize and send their review prompts when the window expires.</p>'
            '</section>'
        )

    return _TEMPLATE.format(
        generated_at=_safe(meta.get("generated_at", "")),
        kpi_outreach=sent_email_today,
        kpi_outreach_sub=f"+ {sent_sms_today} SMS scheduled",
        kpi_sentiment=sentiment_count,
        kpi_sentiment_sub=f"{positive_count} positive · {negative_count} negative",
        kpi_reviews=reviews_total,
        kpi_reviews_sub=f"{reviews_matched} attributed",
        kpi_attribution=f"{attribution_rate:.0f}%",
        kpi_attribution_sub=f"{reviews_matched} of {reviews_total} reviews",
        funnel_rows="".join(funnel_rows),
        sentiment_rows="".join(sentiment_rows),
        routing_bars="".join(routing_bars),
        rbp_bars="".join(rbp_bars),
        send_rows="".join(send_rows),
        queued_section=queued_html,
        line_chart_svg=line_chart_svg,
        line_chart_caption=line_chart_caption,
        pies_html=pies_html,
        count_all=counts["all"],
        count_positive=counts["positive"],
        count_negative=counts["negative"],
        count_awaiting=counts["awaiting"],
    )


_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Post-Close Review Engine · Opendoor</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {{
    --brand-blue: #0040E6;
    --brand-blue-strong: #002F93;
    --brand-blue-300: #709AF1;
    --brand-blue-100: #DFEAF8;
    --brand-blue-50: #F2F4F7;
    --wg-100: #FAF8F7;
    --wg-200: #ECE9E7;
    --wg-300: #DEDAD7;
    --wg-700: #9D9893;
    --wg-800: #736D68;
    --wg-900: #403E3C;
    --wg-950: #21201F;
    --success: #007F5E;
    --success-bg: #EBF5EE;
    --error: #C34143;
    --error-bg: #FAE4E4;
  }}
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; padding: 0;
    background: var(--wg-100); color: var(--wg-900);
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    line-height: 1.5; font-size: 14px;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
  }}
  a {{ color: var(--brand-blue); text-decoration: none; }}
  code {{ font-family: 'SF Mono', Menlo, Consolas, monospace; font-size: 0.92em; }}

  header.topbar {{
    background: var(--wg-950); color: white;
    padding: 14px 32px;
    display: flex; align-items: center; justify-content: space-between;
    border-bottom: 1px solid #2a2927;
  }}
  .brand-mark {{ display: flex; align-items: center; gap: 12px; font-weight: 600; font-size: 15px; letter-spacing: -0.01em; }}
  .brand-mark .logo-dot {{ width: 8px; height: 8px; background: var(--brand-blue); border-radius: 50%; }}
  .brand-mark .divider {{ color: var(--wg-700); font-weight: 400; }}
  .brand-mark .product {{ color: var(--wg-300); font-weight: 500; }}
  .topbar-right {{ display: flex; align-items: center; gap: 16px; }}
  .live-pill {{
    display: inline-flex; align-items: center; gap: 6px;
    background: rgba(0, 127, 94, 0.15); color: #4FE3B0;
    padding: 4px 10px; border-radius: 100px;
    font-size: 11px; font-weight: 500; text-transform: uppercase; letter-spacing: 0.05em;
  }}
  .live-pill .dot {{
    width: 6px; height: 6px; background: #4FE3B0; border-radius: 50%;
    animation: pulse 2s ease-in-out infinite;
  }}
  @keyframes pulse {{
    0%, 100% {{ opacity: 1; transform: scale(1); }}
    50% {{ opacity: 0.4; transform: scale(1.4); }}
  }}
  .last-updated {{ color: #C7C2BE; font-size: 12px; }}
  .refresh-btn {{
    background: rgba(255,255,255,0.08); color: white;
    border: 1px solid rgba(255,255,255,0.12);
    padding: 6px 12px; border-radius: 6px;
    font-family: inherit; font-size: 12px; cursor: pointer;
    transition: all 0.15s ease;
  }}
  .refresh-btn:hover {{ background: rgba(255,255,255,0.12); }}

  main {{ max-width: 1320px; margin: 0 auto; padding: 36px 32px 80px; }}
  .page-header {{ margin-bottom: 32px; }}
  .page-header h1 {{
    font-size: 26px; font-weight: 600; color: var(--wg-950);
    margin: 0 0 6px 0; letter-spacing: -0.02em;
  }}
  .page-header .subtitle {{ color: var(--wg-700); font-size: 13px; }}

  .kpi-grid {{ display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 28px; }}
  .kpi {{
    background: white; border: 1px solid var(--wg-300); border-radius: 12px;
    padding: 22px; transition: all 0.2s ease;
  }}
  .kpi:hover {{ box-shadow: 0 4px 12px rgba(33, 32, 31, 0.06); transform: translateY(-1px); }}
  .kpi.accent {{ border-top: 3px solid var(--brand-blue); }}
  .kpi .label {{
    color: var(--wg-700); font-size: 11px; font-weight: 500;
    text-transform: uppercase; letter-spacing: 0.06em; margin-bottom: 12px;
  }}
  .kpi .value {{
    font-size: 36px; font-weight: 600; color: var(--wg-950);
    line-height: 1; letter-spacing: -0.02em; margin-bottom: 10px;
    font-variant-numeric: tabular-nums;
  }}
  .kpi .subtext {{ color: var(--wg-700); font-size: 12px; }}

  .grid-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 20px; }}
  .card {{
    background: white; border: 1px solid var(--wg-300); border-radius: 12px;
    padding: 24px;
  }}
  .card-header {{
    display: flex; align-items: center; justify-content: space-between;
    margin-bottom: 18px;
  }}
  .card-header h2 {{
    font-size: 13px; font-weight: 600; color: var(--wg-950);
    text-transform: uppercase; letter-spacing: 0.06em; margin: 0;
  }}
  .card-header .sub {{ color: var(--wg-700); font-size: 12px; }}

  .funnel {{ padding: 4px 0; }}
  .funnel-row {{
    display: grid; grid-template-columns: 130px 1fr 100px;
    align-items: center; gap: 14px; padding: 8px 0;
  }}
  .funnel-label {{ font-size: 13px; color: var(--wg-900); font-weight: 500; }}
  .funnel-bar-wrap {{
    height: 28px; background: var(--wg-200); border-radius: 6px;
    overflow: hidden;
  }}
  .funnel-bar {{
    height: 100%; border-radius: 6px;
    background: linear-gradient(90deg, var(--brand-blue) 0%, var(--brand-blue-300) 100%);
    display: flex; align-items: center; justify-content: flex-end;
    padding-right: 10px; color: white; font-size: 12px; font-weight: 500;
  }}
  .funnel-val {{
    text-align: right; color: var(--wg-950); font-weight: 600;
    font-variant-numeric: tabular-nums;
  }}
  .funnel-pct {{ color: var(--wg-700); font-size: 11px; font-weight: 400; margin-left: 4px; }}

  .bar-list {{ margin: 4px 0; }}
  .bar-row {{
    display: grid; grid-template-columns: 130px 1fr 40px;
    align-items: center; gap: 12px; padding: 10px 0;
    border-bottom: 1px solid var(--wg-200);
  }}
  .bar-row:last-child {{ border-bottom: none; }}
  .bar-label {{
    display: flex; align-items: center; gap: 8px;
    color: var(--wg-950); font-weight: 500; font-size: 13px;
  }}
  .bar-label .swatch {{ width: 10px; height: 10px; border-radius: 2px; flex-shrink: 0; }}
  .bar-wrap {{ height: 8px; background: var(--wg-200); border-radius: 4px; overflow: hidden; }}
  .bar {{ height: 100%; border-radius: 4px; transition: width 0.6s ease; }}
  .bar-val {{
    text-align: right; color: var(--wg-950); font-weight: 600;
    font-variant-numeric: tabular-nums; font-size: 13px;
  }}

  .toolbar {{ display: flex; align-items: center; gap: 12px; margin-bottom: 16px; flex-wrap: wrap; }}
  .search-input {{
    flex: 1; min-width: 200px;
    border: 1px solid var(--wg-300); border-radius: 6px;
    padding: 8px 12px 8px 34px;
    font-family: inherit; font-size: 13px; color: var(--wg-900);
    background: white url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='14' height='14' viewBox='0 0 24 24' fill='none' stroke='%239D9893' stroke-width='2'%3E%3Ccircle cx='11' cy='11' r='8'/%3E%3Cline x1='21' y1='21' x2='16.65' y2='16.65'/%3E%3C/svg%3E") no-repeat 12px center;
    transition: all 0.15s ease;
  }}
  .search-input:focus {{
    outline: none; border-color: var(--brand-blue);
    box-shadow: 0 0 0 3px rgba(0,64,230,0.12);
  }}
  .filter-chips {{ display: flex; gap: 6px; }}
  .chip {{
    background: white; border: 1px solid var(--wg-300); color: var(--wg-800);
    padding: 6px 12px; border-radius: 100px;
    font-size: 12px; font-weight: 500; cursor: pointer;
    transition: all 0.15s ease; font-family: inherit;
    display: inline-flex; align-items: center; gap: 6px;
  }}
  .chip:hover {{ border-color: var(--wg-700); color: var(--wg-950); }}
  .chip.active {{ background: var(--wg-950); color: white; border-color: var(--wg-950); }}
  .chip .count {{
    font-size: 11px; padding: 1px 6px; border-radius: 8px;
    background: var(--wg-200); color: var(--wg-800);
  }}
  .chip.active .count {{ background: rgba(255,255,255,0.15); color: white; }}

  .data-table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  .data-table th {{
    text-align: left; padding: 12px 14px;
    color: var(--wg-700); font-weight: 500;
    font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em;
    border-bottom: 1px solid var(--wg-300); background: var(--wg-100);
  }}
  .data-table td {{
    padding: 14px; border-bottom: 1px solid var(--wg-200);
    vertical-align: top;
  }}
  .data-table tr.send-row {{ transition: background 0.1s ease; }}
  .data-table tr.send-row:hover {{ background: var(--brand-blue-50); }}
  .customer-name {{ font-weight: 600; color: var(--wg-950); margin-bottom: 2px; }}
  .customer-meta {{ color: var(--wg-700); font-size: 12px; }}

  .pill {{
    display: inline-flex; align-items: center; gap: 5px;
    padding: 3px 10px; border-radius: 100px;
    font-size: 11px; font-weight: 500; white-space: nowrap;
  }}
  .pill .dot {{ width: 6px; height: 6px; border-radius: 50%; }}
  .pill-positive {{ background: var(--success-bg); color: var(--success); }}
  .pill-positive .dot {{ background: var(--success); }}
  .pill-negative {{ background: var(--error-bg); color: var(--error); }}
  .pill-negative .dot {{ background: var(--error); }}
  .pill-awaiting {{ background: var(--wg-200); color: var(--wg-800); }}
  .pill-awaiting .dot {{ background: var(--wg-700); }}
  .stars {{ font-size: 14px; letter-spacing: 1px; }}

  .legend-note {{ color: var(--wg-700); font-size: 12px; margin-top: 14px; line-height: 1.5; }}
  .legend-swatch {{
    display:inline-block; width:10px; height:10px; border-radius:2px;
    margin-right:6px; vertical-align:middle;
  }}

  /* Line chart */
  .line-chart-wrap {{
    padding: 8px 0 4px 0;
    overflow: hidden;
  }}

  /* Weekly pie grid */
  .pies-grid {{
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 20px;
    padding: 8px 0;
  }}
  .pie-cell {{ text-align: center; }}
  .pie-week {{
    margin-top: 10px;
    font-size: 11px;
    color: var(--wg-700);
    font-weight: 500;
    text-transform: uppercase;
    letter-spacing: 0.04em;
  }}
  .pie-stats {{
    font-size: 12px;
    color: var(--wg-900);
    margin-top: 2px;
    font-weight: 500;
  }}

  footer {{
    color: var(--wg-700); font-size: 11px; text-align: center;
    margin-top: 40px; padding-top: 24px; border-top: 1px solid var(--wg-200);
  }}
  @media (max-width: 980px) {{
    .kpi-grid {{ grid-template-columns: repeat(2, 1fr); }}
    .grid-2 {{ grid-template-columns: 1fr; }}
    .pies-grid {{ grid-template-columns: repeat(2, 1fr); }}
    main {{ padding: 24px 16px; }}
  }}
</style>
</head>
<body>

<header class="topbar">
  <div class="brand-mark">
    <span class="logo-dot"></span>
    <span>Opendoor</span>
    <span class="divider">·</span>
    <span class="product">Review Engine</span>
  </div>
  <div class="topbar-right">
    <span class="live-pill"><span class="dot"></span>Live</span>
    <span class="last-updated">Updated {generated_at}</span>
    <button class="refresh-btn" onclick="location.reload()">↻ Refresh</button>
  </div>
</header>

<main>
  <section class="page-header">
    <h1>Post-Close Review Engine</h1>
    <div class="subtitle">Operator view · syncs from Snowflake every 15 minutes</div>
  </section>

  <section class="kpi-grid">
    <div class="kpi accent">
      <div class="label">Outreach sent today</div>
      <div class="value">{kpi_outreach}</div>
      <div class="subtext">{kpi_outreach_sub}</div>
    </div>
    <div class="kpi">
      <div class="label">Sentiment responses</div>
      <div class="value">{kpi_sentiment}</div>
      <div class="subtext">{kpi_sentiment_sub}</div>
    </div>
    <div class="kpi">
      <div class="label">Reviews posted (14d)</div>
      <div class="value">{kpi_reviews}</div>
      <div class="subtext">{kpi_reviews_sub}</div>
    </div>
    <div class="kpi">
      <div class="label">Attribution rate</div>
      <div class="value">{kpi_attribution}</div>
      <div class="subtext">{kpi_attribution_sub}</div>
    </div>
  </section>

  <section class="card" style="margin-bottom:20px">
    <div class="card-header">
      <h2>Reviews posted per day</h2>
      <span class="sub">{line_chart_caption}</span>
    </div>
    <div class="line-chart-wrap">{line_chart_svg}</div>
    <p class="legend-note">Each point is the count of reviews detected on Trustpilot or BBB that day. Posted reviews are matched back to recent sends via timestamp + UTM.</p>
  </section>

  <section class="card" style="margin-bottom:20px">
    <div class="card-header">
      <h2>Positive vs negative</h2>
      <span class="sub">Last 4 weeks · positive in Opendoor blue</span>
    </div>
    <div class="pies-grid">{pies_html}</div>
    <p class="legend-note">
      <span class="legend-swatch" style="background:#0040E6"></span>Positive (rating ≥ 8)
      <span class="legend-swatch" style="background:#C34143;margin-left:14px"></span>Negative (rating ≤ 7)
    </p>
  </section>

  <section class="grid-2">
    <div class="card">
      <div class="card-header"><h2>Conversion funnel</h2><span class="sub">Today's cohort</span></div>
      <div class="funnel">{funnel_rows}</div>
      <p class="legend-note">Engaged = tapped any rating. Positive = rating ≥ 8. Reviews posted = detected on a public platform.</p>
    </div>
    <div class="card">
      <div class="card-header"><h2>Sentiment distribution</h2><span class="sub">Today's responses</span></div>
      <div class="bar-list">{sentiment_rows}</div>
    </div>
  </section>

  <section class="grid-2">
    <div class="card">
      <div class="card-header"><h2>Where positives were routed</h2><span class="sub">Smart load balancer</span></div>
      <div class="bar-list">{routing_bars}</div>
      <p class="legend-note">Balancer skews toward platforms where the market is under-indexed. CX queue = negative ratings, not a public platform.</p>
    </div>
    <div class="card">
      <div class="card-header"><h2>Reviews posted by platform</h2><span class="sub">Last 14 days</span></div>
      <div class="bar-list">{rbp_bars}</div>
      <p class="legend-note">Detected via platform APIs and scraping. Includes unattributable reviews.</p>
    </div>
  </section>

  {queued_section}

  <section class="card" style="margin-bottom:20px">
    <div class="card-header"><h2>Recent sends</h2><span class="sub" id="sendCount"></span></div>
    <div class="toolbar">
      <input class="search-input" type="text" id="searchInput" placeholder="Search by customer name, market, or subject…">
      <div class="filter-chips">
        <button class="chip active" data-filter="all">All <span class="count">{count_all}</span></button>
        <button class="chip" data-filter="positive">Positive <span class="count">{count_positive}</span></button>
        <button class="chip" data-filter="negative">Negative <span class="count">{count_negative}</span></button>
        <button class="chip" data-filter="awaiting">Awaiting <span class="count">{count_awaiting}</span></button>
      </div>
    </div>
    <table class="data-table">
      <thead>
        <tr>
          <th>Send ID</th><th>Customer</th><th>Status</th><th>Rating</th>
        </tr>
      </thead>
      <tbody>{send_rows}</tbody>
    </table>
  </section>

  <footer>Opendoor Internal · Review Engine v1.0</footer>
</main>

<script>
  let currentFilter = 'all';
  let currentSearch = '';
  const rows = document.querySelectorAll('tr.send-row');
  const sendCount = document.getElementById('sendCount');

  function applyFilters() {{
    let visible = 0;
    rows.forEach(row => {{
      const filterMatch = currentFilter === 'all' || row.dataset.filter === currentFilter;
      const searchMatch = !currentSearch || row.dataset.search.includes(currentSearch);
      const show = filterMatch && searchMatch;
      row.style.display = show ? '' : 'none';
      if (show) visible++;
    }});
    sendCount.textContent = visible + ' of ' + rows.length;
  }}

  document.querySelectorAll('.chip').forEach(chip => {{
    chip.addEventListener('click', () => {{
      document.querySelectorAll('.chip').forEach(c => c.classList.remove('active'));
      chip.classList.add('active');
      currentFilter = chip.dataset.filter;
      applyFilters();
    }});
  }});

  document.getElementById('searchInput').addEventListener('input', e => {{
    currentSearch = e.target.value.toLowerCase();
    applyFilters();
  }});

  applyFilters();
</script>

</body>
</html>
"""

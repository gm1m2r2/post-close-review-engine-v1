-- Post-Close Review Engine, Snowflake schema for the engine's own tables.
-- Run order:
--   1. 000_snowflake_grants.sql  (data team / admin, already done)
--   2. 001_initial_schema.sql    (this file, run as REVIEW_ENGINE_RW_ROLE)
--   3. 002_source_view.sql       (creates DWH.REVIEW_ENGINE.transactions_closed
--                                 as a VIEW reading from DWH source tables.)
-- All tables live in DWH.REVIEW_ENGINE (the schema the data team created for us
-- inside the existing DWH database).

USE ROLE REVIEW_ENGINE_RW_ROLE;
USE DATABASE DWH;
USE SCHEMA REVIEW_ENGINE;

-- =============================================================================
-- Suppression list, opt-outs, active disputes, CX holds.
-- Honor across all channels.
-- =============================================================================
CREATE TABLE IF NOT EXISTS suppression (
    customer_id   STRING        NOT NULL,
    channel       STRING        NOT NULL,            -- 'email' | 'sms' | 'all'
    reason        STRING        NOT NULL,            -- 'unsubscribe' | 'cx_hold' | 'dispute' | 'bounce' | 'manual'
    added_at      TIMESTAMP_NTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    added_by      STRING        NOT NULL,            -- 'customer' | 'cx@opendoor.com' | 'system'
    CONSTRAINT pk_supp PRIMARY KEY (customer_id, channel)
);

-- =============================================================================
-- 2. Sends — one row per outreach attempt
-- =============================================================================
CREATE TABLE IF NOT EXISTS sends (
    send_id          STRING        NOT NULL,
    send_group_id    STRING        NOT NULL,         -- groups email + SMS for one transaction
    transaction_id   STRING        NOT NULL,
    customer_id      STRING        NOT NULL,
    channel          STRING        NOT NULL,         -- 'email' | 'sms'
    template_key     STRING        NOT NULL,         -- 'initial' | 'followup_48h'
    cohort           STRING        NOT NULL,         -- 'cash_offer_phx' | etc
    subject          STRING,                         -- email only
    body_hash        STRING        NOT NULL,         -- sha256 of body, for dedup
    personalization  VARIANT       NOT NULL,         -- merge fields shipped to iterable
    quality_score    FLOAT,                          -- 0..1, retained for back-compat
    scheduled_for    TIMESTAMP_NTZ NOT NULL,
    sent_at          TIMESTAMP_NTZ,
    delivered_at     TIMESTAMP_NTZ,
    opened_at        TIMESTAMP_NTZ,                  -- email only
    bounced          BOOLEAN       DEFAULT FALSE,
    error            STRING,
    CONSTRAINT pk_send PRIMARY KEY (send_id)
);
-- Snowflake auto-clusters via micro-partitions; no manual indexes needed.

-- =============================================================================
-- 3. Sentiment responses
-- =============================================================================
CREATE TABLE IF NOT EXISTS sentiment_responses (
    response_id     STRING        NOT NULL,
    send_id         STRING        NOT NULL,
    send_group_id   STRING        NOT NULL,
    rating          NUMBER(2)     NOT NULL,           -- 1..10
    captured_at     TIMESTAMP_NTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    user_agent      STRING,
    referer         STRING,
    routed_to       STRING        NOT NULL,           -- 'trustpilot' | 'bbb' | 'cx_queue'
                                                        -- Historical rows may also carry 'google' or 'zillow' from
                                                        -- pre-v1 routing; readers should be permissive when querying
                                                        -- old data.
    CONSTRAINT pk_resp PRIMARY KEY (response_id)
);

-- =============================================================================
-- 4. Review posts detected on public platforms
-- =============================================================================
CREATE TABLE IF NOT EXISTS review_posts (
    post_id          STRING        NOT NULL,         -- platform-native id
    platform         STRING        NOT NULL,         -- 'trustpilot' | 'bbb'  (historically: 'google' | 'zillow')
    market           STRING,
    posted_at        TIMESTAMP_NTZ NOT NULL,
    rating           NUMBER(1),                       -- 1..5 (platform-native; Trustpilot and BBB both use a 5-star scale)
    review_text_hash STRING,                         -- never store body, just hash for dedup
    matched_send_id  STRING,                          -- nullable: probabilistic match
    match_confidence FLOAT,                          -- 0..1
    detected_at      TIMESTAMP_NTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT pk_post PRIMARY KEY (post_id, platform)
);

-- =============================================================================
-- 5. Journey state — one row per transaction, drives the lifecycle
-- =============================================================================
CREATE TABLE IF NOT EXISTS journey_state (
    transaction_id   STRING        NOT NULL,
    customer_id      STRING        NOT NULL,
    current_state    STRING        NOT NULL,         -- see JourneyState enum
    entered_at       TIMESTAMP_NTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT pk_journey PRIMARY KEY (transaction_id)
);

-- Append-only audit log of every state change
CREATE TABLE IF NOT EXISTS journey_events (
    event_id         STRING        NOT NULL DEFAULT UUID_STRING(),
    transaction_id   STRING        NOT NULL,
    customer_id      STRING        NOT NULL,
    from_state       STRING,
    to_state         STRING        NOT NULL,
    event            STRING        NOT NULL,
    payload          VARIANT,
    occurred_at      TIMESTAMP_NTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT pk_jev PRIMARY KEY (event_id)
);

-- =============================================================================
-- 6. Dead-letter queue for failed sends
-- =============================================================================
CREATE TABLE IF NOT EXISTS dlq (
    dlq_id          STRING        NOT NULL,
    transaction_id  STRING,
    stage           STRING        NOT NULL,         -- 'personalize' | 'quality_gate' | 'send'
    error           STRING        NOT NULL,
    payload         VARIANT,
    failed_at       TIMESTAMP_NTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    retry_count     NUMBER(2)     NOT NULL DEFAULT 0,
    resolved_at     TIMESTAMP_NTZ,
    CONSTRAINT pk_dlq PRIMARY KEY (dlq_id)
);

-- =============================================================================
-- Views for the dashboard
-- =============================================================================
CREATE OR REPLACE VIEW funnel_daily AS
SELECT
    DATE_TRUNC('day', s.sent_at)                     AS day,
    COUNT(DISTINCT s.send_group_id)                  AS transactions_outreached,
    COUNT_IF(s.opened_at IS NOT NULL)                AS opens,
    COUNT(DISTINCT r.response_id)                    AS sentiment_responses,
    COUNT_IF(r.rating >= 8)                          AS positive_responses,    -- 8-10 on the 10-point scale
    COUNT_IF(r.rating <  8)                          AS negative_responses,    -- 1-7 on the 10-point scale
    COUNT(DISTINCT p.post_id)                        AS reviews_posted
FROM sends s
LEFT JOIN sentiment_responses r USING (send_id)
LEFT JOIN review_posts p ON p.matched_send_id = s.send_id
WHERE s.sent_at IS NOT NULL
GROUP BY 1
ORDER BY 1 DESC;

-- platform_balance: 30-day per-platform / per-market review counts.
--
-- v1 doesn't consume this view — the picker in src/sentiment.py is a flat
-- 50/50 over (Trustpilot, BBB) with no per-market signal. The view stays
-- defined so analytics + dashboards can query it ad-hoc and so a future
-- re-introduction of a load balancer can drop straight back into it.
CREATE OR REPLACE VIEW platform_balance AS
SELECT
    p.platform,
    p.market,
    COUNT(*) AS reviews_last_30d,
    AVG(p.rating) AS avg_rating
FROM review_posts p
WHERE p.posted_at >= DATEADD('day', -30, CURRENT_DATE)
GROUP BY 1, 2;

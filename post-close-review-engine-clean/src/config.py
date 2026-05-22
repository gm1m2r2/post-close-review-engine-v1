"""Typed settings via pydantic. Loaded once at process startup, immutable thereafter.

All config flows from environment variables (12-factor). Reading config from
the code goes through `get_settings()`. Tests pass an override.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Optional

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Pipeline ---
    pipeline_enabled: bool = Field(True, alias="REVIEW_ENGINE_ENABLED")
    # wait_window_days: how long the pipeline holds back closes before
    # emitting. Default 0 since we fire on COE and iterable's journey
    # owns the wait. Bump >0 only when running in legacy direct-send mode.
    wait_window_days: int = 0
    # How far back the pipeline scans on each pass to catch AX_LEADS data
    # lag and missed runs. Idempotency prevents double-fires inside this
    # window.
    pipeline_lookback_days: int = 7
    sms_followup_offset_hours: int = 48
    # Default 4 hours. The upstream airflow DAG that refreshes
    # ACQ_L2_FLIP_DETAILS runs every ~4h, so polling more frequently than
    # that doesn't gain anything but burns warehouse credits.
    cron_interval_minutes: int = 240

    # --- Iterable ---
    # When iterable_use_events=True (the new default once marketing has the
    # journey live), the pipeline emits a track event and iterable's journey
    # owns the actual send. When False, falls back to the deprecated direct
    # /api/email/target path that requires a campaignId.
    iterable_use_events: bool = Field(True, alias="ITERABLE_USE_EVENTS")
    iterable_api_key: SecretStr = Field(..., alias="ITERABLE_API_KEY")
    # campaign_id is only used in legacy direct-send mode. Safe to leave at 0
    # once we're on the event flow. Treat empty-string env values as unset
    # so K8s Secret templates with `ITERABLE_CAMPAIGN_ID: ""` don't crash
    # pydantic at startup.
    iterable_campaign_id: int = Field(0, alias="ITERABLE_CAMPAIGN_ID")

    @field_validator("iterable_campaign_id", mode="before")
    @classmethod
    def _empty_str_to_default_campaign(cls, v):
        if v == "" or v is None:
            return 0
        return v
    iterable_webhook_token: SecretStr = Field(..., alias="ITERABLE_WEBHOOK_TOKEN")
    email_from_address: str = "sellers@opendoor.com"
    email_from_name: str = "Opendoor"
    email_reply_to: str = "feedback@opendoor.com"

    # --- Twilio ---
    twilio_account_sid: str = Field(..., alias="TWILIO_ACCOUNT_SID")
    twilio_auth_token: SecretStr = Field(..., alias="TWILIO_AUTH_TOKEN")
    twilio_from_number: Optional[str] = Field(None, alias="TWILIO_FROM_NUMBER")
    twilio_messaging_service_sid: Optional[str] = Field(None, alias="TWILIO_MESSAGING_SERVICE_SID")
    sms_quiet_hours_start: int = 21
    sms_quiet_hours_end: int = 8

    # --- Snowflake ---
    snowflake_account: str = Field(..., alias="SNOWFLAKE_ACCOUNT")
    snowflake_user: str = Field(..., alias="SNOWFLAKE_USER")
    snowflake_password: SecretStr = Field(..., alias="SNOWFLAKE_PASSWORD")
    snowflake_warehouse: str = Field(..., alias="SNOWFLAKE_WAREHOUSE")
    snowflake_database: str = Field(..., alias="SNOWFLAKE_DATABASE")
    snowflake_role: str = Field("REVIEW_ENGINE_RW_ROLE", alias="SNOWFLAKE_ROLE")

    # --- Review platforms ---
    # v1 routes positive responders to Trustpilot and BBB only. Trustpilot
    # creds are used by attribution.poll_trustpilot_reviews. BBB does not
    # expose a public API key — the poller scrapes the public profile.
    trustpilot_api_key: Optional[SecretStr] = Field(None, alias="TRUSTPILOT_API_KEY")
    trustpilot_api_secret: Optional[SecretStr] = Field(None, alias="TRUSTPILOT_API_SECRET")
    trustpilot_business_unit_id: Optional[str] = Field(None, alias="TRUSTPILOT_BUSINESS_UNIT_ID")

    # --- Slack ---
    slack_cx_webhook_url: Optional[SecretStr] = Field(None, alias="SLACK_CX_WEBHOOK_URL")
    slack_ops_webhook_url: Optional[SecretStr] = Field(None, alias="SLACK_OPS_WEBHOOK_URL")

    # --- Server ---
    server_host: str = "0.0.0.0"
    server_port: int = 8080
    admin_api_key: SecretStr = Field(..., alias="ADMIN_API_KEY")  # for /admin endpoints
    public_base_url: str = "https://opendoor.com"

    # HMAC key used to sign /r/{send_id} rating URLs. The pipeline stamps
    # &t=<hmac> on every outbound rating URL; the server verifies it when
    # present. Operator flips RATING_URL_REQUIRE_SIGNATURE=true after the
    # in-flight email tail has aged out (~30 days) to make signatures
    # mandatory.
    sentiment_url_secret: SecretStr = Field(..., alias="SENTIMENT_URL_SECRET")
    rating_url_require_signature: bool = Field(
        False, alias="RATING_URL_REQUIRE_SIGNATURE"
    )

    # --- Observability ---
    log_level: str = "INFO"
    log_format: str = "json"  # "json" or "pretty"
    sentry_dsn: Optional[str] = Field(None, alias="SENTRY_DSN")


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]

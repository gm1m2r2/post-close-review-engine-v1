"""Structured logging + metrics + tracing.

Production deployments get JSON logs (parseable by Datadog/Loki/etc) and
Prometheus-style metrics scraped at /metrics. Local dev gets pretty logs
and a no-op metrics backend.

Wire in:
  - configure_logging() before anything else
  - metrics.increment() / metrics.observe() throughout the code
  - get_logger(__name__) for module-level loggers
"""
from __future__ import annotations

import logging
import os
import sys
import time
from contextlib import contextmanager
from typing import Optional

import structlog
from prometheus_client import (  # type: ignore
    CONTENT_TYPE_LATEST,
    Counter,
    Histogram,
    generate_latest,
)


# =============================================================================
# Logging
# =============================================================================

def configure_logging(*, level: str = "INFO", json_output: Optional[bool] = None) -> None:
    """Set up structlog with JSON in prod, pretty in dev.

    Call this once at process startup.
    """
    if json_output is None:
        json_output = os.environ.get("LOG_FORMAT", "json").lower() == "json"

    timestamper = structlog.processors.TimeStamper(fmt="iso", utc=True)
    shared = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        timestamper,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    if json_output:
        renderer = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=sys.stdout.isatty())

    structlog.configure(
        processors=shared + [renderer],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )

    # Route stdlib logging through structlog too
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        stream=sys.stdout,
        format="%(message)s",
    )


def get_logger(name: str):
    return structlog.get_logger(name)


# =============================================================================
# Metrics
# =============================================================================

_counters: dict[str, Counter] = {}
_histograms: dict[str, Histogram] = {}


def _counter(name: str, label_names: list[str]) -> Counter:
    key = name + "|" + ",".join(sorted(label_names))
    if key not in _counters:
        _counters[key] = Counter(name.replace(".", "_"), name, label_names)
    return _counters[key]


def _histogram(name: str, label_names: list[str]) -> Histogram:
    key = name + "|" + ",".join(sorted(label_names))
    if key not in _histograms:
        _histograms[key] = Histogram(name.replace(".", "_"), name, label_names)
    return _histograms[key]


class _Metrics:
    """Thin façade so call sites don't need to know about Prometheus types."""

    def increment(self, name: str, value: int = 1,
                  tags: Optional[dict[str, str]] = None) -> None:
        tags = tags or {}
        c = _counter(name, list(tags.keys()))
        c.labels(**tags).inc(value) if tags else c.inc(value)

    def observe(self, name: str, value: float,
                tags: Optional[dict[str, str]] = None) -> None:
        tags = tags or {}
        h = _histogram(name, list(tags.keys()))
        h.labels(**tags).observe(value) if tags else h.observe(value)

    @contextmanager
    def timer(self, name: str, tags: Optional[dict[str, str]] = None):
        start = time.perf_counter()
        try:
            yield
        finally:
            self.observe(name + ".duration_seconds", time.perf_counter() - start, tags)

    def render(self) -> tuple[bytes, str]:
        """Render Prometheus exposition format for /metrics."""
        return generate_latest(), CONTENT_TYPE_LATEST


metrics = _Metrics()


# =============================================================================
# Helpful preset metric names — call sites use these strings everywhere
# =============================================================================
class M:
    PIPELINE_RUN = "pipeline.run"
    PIPELINE_SEND_OK = "pipeline.send.ok"
    PIPELINE_SEND_ERROR = "pipeline.send.error"
    QUALITY_GATE_PASS = "quality_gate.pass"
    QUALITY_GATE_FAIL = "quality_gate.fail"
    SENTIMENT_CAPTURED = "sentiment.captured"
    REVIEW_ATTRIBUTED = "review.attributed"
    WEBHOOK_RECEIVED = "webhook.received"
    JOURNEY_TRANSITION = "journey.transition"

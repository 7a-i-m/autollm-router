# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Track routing outcomes, token usage and estimated cost across upstream attempts.

Each client request gets a Trace. All traces share the application's Monitor
so they can update the same metrics and avoid charging twice for a container.
Disabling Prometheus leaves cost estimates and structured request logs enabled.
"""

from __future__ import annotations

import json
import logging
from collections import OrderedDict
from dataclasses import dataclass, field
from math import isfinite
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

if TYPE_CHECKING:
    from .catalog import Catalog
    from .config import Config

logger = logging.getLogger(__name__)
CONFIDENCE_BUCKETS = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95, 0.99, 1.0)
LATENCY_BUCKETS = (0.005, 0.025, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 120, 300)


class _Metrics:
    """Group Prometheus collectors for request outcomes, timings and upstream usage."""

    def __init__(self, registry: CollectorRegistry) -> None:
        """Register collectors in the app's own registry so separate apps stay isolated."""
        usage = ("phase", "provider", "configuration", "model")
        self.requests = Counter(
            "autollm_requests",
            "Completed requests.",
            ("endpoint", "provider", "configuration", "model", "effort", "result"),
            registry=registry,
        )
        self.decisions = Counter(
            "autollm_decisions",
            "Decision attempts.",
            ("provider", "model", "result"),
            registry=registry,
        )
        self.confidence = Histogram(
            "autollm_decision_confidence",
            "Confidence of a valid decision.",
            ("configuration",),
            buckets=CONFIDENCE_BUCKETS,
            registry=registry,
        )
        self.fallbacks = Counter(
            "autollm_fallbacks", "Fallbacks by cause.", ("cause",), registry=registry
        )
        self.errors = Counter(
            "autollm_errors", "Failed requests.", ("endpoint",), registry=registry
        )
        self.cancellations = Counter(
            "autollm_cancellations", "Cancelled requests.", ("endpoint",), registry=registry
        )
        self.active = Gauge("autollm_active_requests", "Active requests.", registry=registry)
        self.waiting = Gauge("autollm_waiting_requests", "Queued requests.", registry=registry)
        self.latencies = {
            phase: Histogram(
                f"autollm_{phase}_seconds",
                f"Request {phase} in seconds.",
                ("endpoint",),
                buckets=LATENCY_BUCKETS,
                registry=registry,
            )
            for phase in ("wait", "routing", "upstream", "ttft", "duration")
        }
        self.tokens = Counter(
            "autollm_tokens",
            "Reported tokens by disjoint category.",
            (*usage, "kind"),
            registry=registry,
        )
        self.cost = Counter(
            "autollm_cost_usd", "Estimated costs with known rates in USD.", usage, registry=registry
        )
        self.missing_usage = Counter(
            "autollm_missing_usage",
            "Attempts without usable token counts.",
            usage,
            registry=registry,
        )


class Monitor:
    """Share accounting settings, optional metrics and recent container charges."""

    def __init__(self, config: Config, catalog: Catalog) -> None:
        """Use the same provider and pricing definitions as the router."""
        self.config = config
        self.catalog = catalog
        self.registry = CollectorRegistry() if config.prometheus else None
        self.metrics = _Metrics(self.registry) if self.registry is not None else None
        self.sessions: OrderedDict[tuple[str, str], float] = OrderedDict()

    def active(self, delta: int) -> None:
        """Adjust the count of occupied request slots, including open streams."""
        if self.metrics:
            self.metrics.active.inc(delta)

    def waiting(self, delta: int) -> None:
        """Track requests entering or leaving the admission queue."""
        if self.metrics:
            self.metrics.waiting.inc(delta)


def _count(value: object) -> bool:
    """Check the token count range and reject booleans, which Python treats as integers."""
    return type(value) is int and 0 <= value < 2**63


def _tokens(usage: object) -> dict[str, int] | None:
    """Normalize Responses and Chat Completions usage into distinct billing categories.

    Return None when totals are missing or the reported breakdown is inconsistent.
    """
    if not isinstance(usage, dict):
        return None
    inputs = usage.get("input_tokens", usage.get("prompt_tokens"))
    outputs = usage.get("output_tokens", usage.get("completion_tokens"))
    details = usage.get("input_tokens_details", usage.get("prompt_tokens_details", {}))
    if details is None:
        details = {}
    if not isinstance(details, dict):
        return None
    cached = details.get("cached_tokens", 0)
    writes = details.get("cache_write_tokens", 0)
    lifetimes = details.get("cache_write_tokens_details", {})
    if lifetimes is None:
        lifetimes = {}
    if not isinstance(lifetimes, dict):
        return None
    extended = lifetimes.get("ttl_12h_tokens", 0)
    if not all(_count(n) for n in (inputs, outputs, cached, writes, extended)):
        return None
    # Input includes cache reads and writes. The 12-hour writes are a subset
    # of all writes, so only the remainder gets the default 30-minute rate.
    if cached + writes > inputs or extended > writes:
        return None
    if lifetimes.get("ttl_30m_tokens", writes - extended) != writes - extended:
        return None
    return {
        "input": inputs - cached - writes,
        "cached_input": cached,
        "cache_write": writes - extended,
        "cache_write_12h": extended,
        # Reasoning tokens are already included in output.
        "output": outputs,
    }


def _cost(tokens: dict[str, int] | None, rates: dict[str, float] | None) -> float | None:
    """Estimate USD for one attempt using catalog rates per million tokens."""
    if not tokens or not rates:
        return None
    # Total input, including cached tokens, selects the rate tier for the whole request.
    inputs = sum(tokens.values()) - tokens["output"]
    threshold = rates.get("long_context_threshold")
    prefix = "long_" if threshold is not None and inputs > threshold else ""
    total = 0.0
    for kind, count in tokens.items():
        if count:
            rate = rates.get(prefix + kind)
            # A missing price for a used category makes this estimate unknown.
            # An explicit zero rate is valid.
            if rate is None:
                return None
            total += (count / 1_000_000) * rate
    return total if isfinite(total) else None


def _probability(value: object) -> float | None:
    """Keep valid confidence and probability values for diagnostics."""
    # The range check also rejects infinities and NaN.
    if isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= 1:
        return float(value)
    return None


@dataclass
class Trace:
    """Collect timings, decisions and charges until a client request ends.

    A generation fallback can change ``selected`` while ``choice`` retains the
    original decision. Each attempt keeps its own provider and token counts.
    """

    monitor: Monitor
    endpoint: str
    request_id: str = field(default_factory=lambda: uuid4().hex)
    started: float = field(default_factory=monotonic)
    wait: float | None = None
    filtering: float | None = None
    routing: float | None = None
    upstream: float | None = None
    ttft: float | None = None
    decision_time: float | None = None
    selected: str | None = None
    provider: str | None = None
    excluded: dict[str, str] = field(default_factory=dict)
    prompt_hash: str | None = None
    choice: str | None = None
    confidence: float | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    fallbacks: list[str] = field(default_factory=list)
    usage: list[dict[str, object]] = field(default_factory=list)
    partial: bool = False
    failed: bool = False
    cost_usd: float | None = None
    container_cost_usd: float | None = None

    def decision(
        self,
        choice: str | None,
        confidence: object = None,
        probabilities: dict[str, float] | None = None,
    ) -> None:
        """Count a decision attempt and associate confidence only with an eligible choice."""
        config = self.monitor.config
        if choice in config.models and choice not in self.excluded:
            self.choice = choice
            self.confidence = _probability(confidence)
            # Cap the size of the probability breakdown written to the request log.
            if probabilities and len(probabilities) <= 64:
                self.probabilities = {
                    name: score
                    for name, raw in probabilities.items()
                    if name in config.models
                    and name not in self.excluded
                    and (score := _probability(raw)) is not None
                }
        if metrics := self.monitor.metrics:
            model = config.decision_model
            metrics.decisions.labels(
                model.provider, model.model, "valid" if self.choice else "failed"
            ).inc()
            if self.choice and self.confidence is not None:
                metrics.confidence.labels(self.choice).observe(self.confidence)

    def fallback(self, cause: str) -> None:
        """Preserve fallback causes in the order they occurred for this request."""
        self.fallbacks.append(cause)
        if metrics := self.monitor.metrics:
            metrics.fallbacks.labels(cause).inc()

    def record_usage(self, phase: str, usage: object, configuration: str | None = None) -> None:
        """Account for one decision or generation attempt, even if usage is missing.

        Pass the attempted configuration when it differs from the current selection.
        Decision costs always belong to the configured decision model.
        """
        config = self.monitor.config
        if phase == "decision":
            configuration = None
            model = config.decision_model
        else:
            configuration = configuration or self.selected
            if configuration is None:
                raise ValueError("A generation attempt requires a configuration")
            model = config.models[configuration]
        base = config.providers[model.provider].base_url
        tokens = _tokens(usage)
        reasoning = None
        if tokens and isinstance(usage, dict):
            details = usage.get("output_tokens_details", usage.get("completion_tokens_details"))
            if isinstance(details, dict):
                reported = details.get("reasoning_tokens")
                if _count(reported) and reported <= tokens["output"]:
                    reasoning = reported
        cost = _cost(tokens, self.monitor.catalog.prices(base, model.model, phase))
        # Keep the subtotal of known charges even if another attempt cannot be priced.
        if cost is None:
            self.partial = True
        else:
            self.cost_usd = (self.cost_usd or 0) + cost
        self.usage.append(
            {
                "phase": phase,
                "configuration": configuration,
                "provider": model.provider,
                "model": model.model,
                "tokens": tokens,
                "reasoning_tokens": reasoning,
                "cost_usd": cost,
                "partial": cost is None,
            }
        )
        if metrics := self.monitor.metrics:
            labels = (phase, model.provider, configuration or "", model.model)
            if tokens is None:
                metrics.missing_usage.labels(*labels).inc()
            else:
                for kind, count in tokens.items():
                    metrics.tokens.labels(*labels, kind).inc(count)
            if cost is not None:
                metrics.cost.labels(*labels).inc(cost)

    def container(
        self,
        provider: str,
        container_id: str | None = None,
        memory_limit: str | None = None,
        created: bool = False,
    ) -> None:
        """Estimate the initial session only for confirmed creations with known memory.

        The elapsed billable duration and minute-pricing eligibility are opaque.
        A call, citation or download alone cannot establish a charge.
        """
        self.partial = True
        if (
            not created
            or not isinstance(container_id, str)
            or not 0 < len(container_id) <= 512
            or not isinstance(memory_limit, str)
        ):
            return
        base = self.monitor.config.providers[provider].base_url
        price = (self.monitor.catalog.container_prices(base) or {}).get(memory_limit)
        sessions = self.monitor.sessions
        key = (provider, container_id)
        now = monotonic()
        # All entries have the same retention period, so the oldest expires first.
        # This 24-hour window only controls duplicate accounting. The provider
        # determines when the actual container expires.
        while sessions and next(iter(sessions.values())) <= now:
            sessions.popitem(last=False)
        if price is None or key in sessions:
            return
        sessions[key] = now + 86_400
        if len(sessions) > 10_000:
            sessions.popitem(last=False)
        self.container_cost_usd = (self.container_cost_usd or 0) + price
        self.cost_usd = (self.cost_usd or 0) + price
        if metrics := self.monitor.metrics:
            model = self.monitor.config.models.get(self.selected or "")
            metrics.cost.labels(
                "generation", provider, self.selected or "", model.model if model else ""
            ).inc(price)

    def finish(self, status: int, cancelled: bool = False) -> None:
        """Publish one final request outcome and emit a log of safe diagnostic fields."""
        config = self.monitor.config
        candidate = config.models.get(self.selected or "")
        provider = candidate.provider if candidate else self.provider
        model = candidate.model if candidate else None
        effort = candidate.reasoning_effort if candidate else None
        # The provider can send an SSE failure after committing HTTP 200.
        result = "cancelled" if cancelled else "error" if status >= 400 or self.failed else "ok"
        timings = {
            "wait": self.wait,
            "routing": self.routing,
            "upstream": self.upstream,
            "ttft": self.ttft,
            "duration": monotonic() - self.started,
        }
        if metrics := self.monitor.metrics:
            metrics.requests.labels(
                self.endpoint,
                provider or "",
                self.selected or "",
                model or "",
                effort or "",
                result,
            ).inc()
            if cancelled:
                metrics.cancellations.labels(self.endpoint).inc()
            elif result == "error":
                metrics.errors.labels(self.endpoint).inc()
            for name, seconds in timings.items():
                if seconds is not None:
                    metrics.latencies[name].labels(self.endpoint).observe(seconds)
        # Keep the request ID in logs only. A metric label per request would
        # create unbounded time series. Only serialize the fields listed here.
        logger.info(
            json.dumps(
                {
                    "request_id": self.request_id,
                    "endpoint": self.endpoint,
                    "status": status,
                    "result": result,
                    "configuration": self.selected,
                    "provider": provider,
                    "model": model,
                    "effort": effort,
                    "decision_provider": config.decision_model.provider,
                    "decision_model": config.decision_model.model,
                    "choice": self.choice,
                    "excluded": self.excluded,
                    "confidence": self.confidence,
                    "probabilities": self.probabilities,
                    "fallbacks": self.fallbacks,
                    "prompt_hash": self.prompt_hash,
                    "usage": self.usage,
                    "partial": self.partial,
                    "cost_usd": self.cost_usd,
                    "container_cost_usd": self.container_cost_usd,
                    "seconds": {
                        **timings,
                        "filtering": self.filtering,
                        "decision": self.decision_time,
                    },
                },
                allow_nan=False,
            )
        )

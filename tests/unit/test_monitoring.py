# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

import json
import logging

import pytest
from prometheus_client import generate_latest

from autollm_router.catalog import load_catalog
from autollm_router.config import Config
from autollm_router.monitoring import Monitor, Trace, _cost, _tokens


def make_monitor(*, enabled: bool = True) -> Monitor:
    config = Config.model_validate(
        {
            "providers": {
                "primary": {"base_url": "https://api.openai.com/v1"},
                "other": {"base_url": "https://api.openai.com/v1"},
                "private": {"base_url": "https://private.example/v1"},
            },
            "decision_model": {"provider": "primary", "model": "gpt-6-luna"},
            "models": {
                "a": {"provider": "primary", "model": "gpt-6.2-sol", "description": "private text"},
                "b": {"provider": "private", "model": "gpt-6.2-sol", "description": "Local chat."},
            },
            "fallback": ["a"],
            "custom_prompt": "private policy",
            "prometheus": enabled,
        }
    )
    return Monitor(config, load_catalog())


def test_cost_and_token_dimensions() -> None:
    monitor = make_monitor()
    trace = Trace(monitor, "responses", selected="a")
    trace.record_usage("decision", {"input_tokens": 3, "output_tokens": 2})
    trace.record_usage(
        "generation",
        {
            "input_tokens": 100,
            "input_tokens_details": {
                "cached_tokens": 20,
                "cache_write_tokens": 30,
                "cache_write_tokens_details": {"ttl_12h_tokens": 10, "ttl_30m_tokens": 20},
            },
            "output_tokens": 10,
            "output_tokens_details": {"reasoning_tokens": 8},
        },
    )
    assert trace.usage[1]["tokens"] == {
        "input": 50,
        "cached_input": 20,
        "cache_write": 20,
        "cache_write_12h": 10,
        "output": 10,
    }
    assert trace.usage[1]["reasoning_tokens"] == 8
    generation = (50 * 2 + 20 * 0.1 + 20 * 2.5 + 10 * 5 + 10 * 10) / 1_000_000
    decision = 3 * 0.1 / 1_000_000
    assert trace.cost_usd == pytest.approx(generation + decision)
    assert not trace.partial
    registry = monitor.registry
    assert registry is not None
    for phase, name, model, expected in [
        ("decision", "", "gpt-6-luna", decision),
        ("generation", "a", "gpt-6.2-sol", generation),
    ]:
        labels = {"phase": phase, "provider": "primary", "configuration": name, "model": model}
        assert registry.get_sample_value("autollm_cost_usd_total", labels) == pytest.approx(
            expected
        )


def test_long_context_and_explicit_zero_rates() -> None:
    tokens = _tokens(
        {
            "prompt_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": 4},
            "completion_tokens": 1,
        }
    )
    rates = {"input": 1.0, "output": 2.0, "cached_input": 0.0}
    assert _cost(tokens, rates) == pytest.approx(98 / 1_000_000)
    assert _cost(tokens, dict.fromkeys(rates, 0.0)) == 0
    assert _cost(tokens, {"input": 1.0, "output": 2.0}) is None
    rates["long_context_threshold"] = 99
    assert _cost(tokens, rates) is None
    rates.update(long_cached_input=1, long_input=2, long_output=3)
    assert _cost(tokens, rates) == pytest.approx((96 * 2 + 4 + 3) / 1_000_000)
    nullable = _tokens({"prompt_tokens": 1, "completion_tokens": 2, "prompt_tokens_details": None})
    assert nullable and nullable["input"] == 1


def test_null_cache_category_preserves_token_totals() -> None:
    trace = Trace(make_monitor(), "chat/completions", selected="a")
    trace.record_usage(
        "generation",
        {
            "prompt_tokens": 100,
            "completion_tokens": 10,
            "prompt_tokens_details": {"cached_tokens": 20, "cache_write_tokens": None},
        },
    )
    assert trace.usage[0]["tokens"] == {
        "input": 80,
        "cached_input": 20,
        "cache_write": 0,
        "cache_write_12h": 0,
        "output": 10,
    }
    assert trace.partial and trace.usage[0]["partial"]


def test_pending_usage_is_scoped_to_account() -> None:
    monitor = make_monitor()
    started = Trace(monitor, "responses", selected="a", provider="primary")
    started.observe_usage({"id": "resp_a", "status": "queued"})
    started.finish_usage()
    final = {"id": "resp_a", "usage": {"input_tokens": 2, "output_tokens": 1}}
    other = Trace(monitor, "response_resource", selected="b", provider="private")
    other.observe_usage(final)
    other.finish_usage()
    assert not other.usage
    assert ("primary", "resp_a") in monitor.pending
    monitor.pending["primary", "resp_a"] = 0
    expired = Trace(monitor, "response_resource", selected="a", provider="primary")
    expired.observe_usage(final)
    expired.finish_usage()
    assert not expired.usage and not monitor.pending


@pytest.mark.parametrize(
    "bad_usage",
    [
        None,
        [],
        {},
        {"input_tokens": 4},
        {"input_tokens": -3, "output_tokens": 0},
        {"prompt_tokens": True, "completion_tokens": 8},
        {"input_tokens": 1, "output_tokens": 1, "input_tokens_details": "invalid"},
        {"input_tokens": 1, "output_tokens": 1, "input_tokens_details": {"cached_tokens": 2}},
    ],
)
def test_missing_usage_and_unknown_prices(bad_usage: object) -> None:
    monitor = make_monitor()
    trace = Trace(monitor, "chat/completions", selected="b")
    trace.record_usage("generation", bad_usage, "a")
    trace.record_usage("generation", {"prompt_tokens": 5, "completion_tokens": 1})
    assert trace.partial and trace.cost_usd is None
    assert trace.usage[0]["tokens"] is None
    assert trace.usage[1]["tokens"] is not None
    registry = monitor.registry
    assert registry is not None
    labels = {
        "phase": "generation",
        "provider": "primary",
        "configuration": "a",
        "model": "gpt-6.2-sol",
    }
    assert registry.get_sample_value("autollm_missing_usage_total", labels) == 1
    assert registry.get_sample_value("autollm_cost_usd_total", labels) is None
    assert (
        registry.get_sample_value(
            "autollm_tokens_total",
            {
                **labels,
                "kind": "input",
                "configuration": "b",
                "provider": "private",
            },
        )
        == 5
    )


def test_confidence_belongs_to_original_valid_decision() -> None:
    monitor = make_monitor()
    registry = monitor.registry
    assert registry is not None
    for invalid in (None, True, -0.01, 1.001, float("nan"), float("inf"), "1"):
        Trace(monitor, "responses").decision("a", invalid)
    for choice in (None, "not-configured", "b"):
        Trace(monitor, "responses", excluded={"b": "unsupported"}).decision(choice, 0.95)
    Trace(monitor, "responses", selected="a").finish(200)
    assert b"autollm_decision_confidence_count" not in generate_latest(registry)
    for confidence in (0, 0.123, 1):
        trace = Trace(monitor, "responses")
        trace.decision("a", confidence)
        trace.fallback("connection")
        trace.selected = "b"
        trace.finish(200)
    name = "autollm_decision_confidence"
    assert registry.get_sample_value(f"{name}_count", {"configuration": "a"}) == 3
    assert registry.get_sample_value(f"{name}_count", {"configuration": "b"}) is None
    assert registry.get_sample_value(f"{name}_bucket", {"configuration": "a", "le": "0.1"}) == 1
    assert registry.get_sample_value("autollm_fallbacks_total", {"cause": "connection"}) == 3


def test_container_estimates_are_partial_and_deduplicated_by_account() -> None:
    monitor = make_monitor()
    trace = Trace(monitor, "containers")
    trace.container("primary", "cntr_example", "4g", created=True)
    trace.container("primary", "cntr_example", "4g", created=True)
    assert trace.partial and trace.cost_usd == pytest.approx(0.12)
    reused = Trace(monitor, "responses", selected="a")
    reused.container("primary", "cntr_example", "4g", created=True)
    reused.container("primary", "cntr_opaque", "1g")
    reused.container("primary", "cntr_unknown", created=True)
    assert reused.partial and reused.cost_usd is None
    other = Trace(monitor, "containers")
    other.container("other", "cntr_example", "4g", created=True)
    assert other.cost_usd == pytest.approx(0.12)
    registry = monitor.registry
    assert registry is not None
    assert b"cntr_" not in generate_latest(registry)
    monitor.sessions[("primary", "cntr_example")] = 0
    other.container("other", "new", "1g", created=True)
    assert ("primary", "cntr_example") not in monitor.sessions


def test_no_metrics_keeps_sanitized_structured_logs(caplog: pytest.LogCaptureFixture) -> None:
    monitor = make_monitor(enabled=False)
    monitor.active(1)
    monitor.waiting(1)
    trace = Trace(monitor, "responses", selected="a")
    trace.decision("a", 0.8, {"a": 0.8, "b": float("nan"), "private key": 0.4})
    trace.record_usage("generation", {"input_tokens": 1, "output_tokens": 4, "private": "token"})
    trace.container("primary", "private container")
    with caplog.at_level(logging.INFO, logger="autollm_router.monitoring"):
        trace.finish(200)
    assert monitor.registry is None and monitor.metrics is None
    assert "private" not in caplog.text
    entry = json.loads(caplog.messages[-1])
    assert entry["probabilities"] == {"a": 0.8}
    assert entry["configuration"] == "a"
    assert entry["cost_usd"] == pytest.approx(42 / 1_000_000)
    assert entry["partial"] is True
    assert entry["request_id"] == trace.request_id
    assert entry["request_id"] != Trace(monitor, "responses").request_id


def test_admission_cancellation_and_latency_metrics() -> None:
    monitor = make_monitor()
    registry = monitor.registry
    assert registry is not None
    monitor.waiting(1)
    assert registry.get_sample_value("autollm_waiting_requests") == 1
    monitor.waiting(-1)
    monitor.active(1)
    assert registry.get_sample_value("autollm_active_requests") == 1
    Trace(monitor, "responses", wait=0.1, routing=0.2, ttft=0.3, upstream=0.4).finish(200, True)
    monitor.active(-1)
    Trace(monitor, "responses").finish(429)
    labels = {"endpoint": "responses"}
    for series in (
        "cancellations_total",
        "errors_total",
        "wait_seconds_count",
        "ttft_seconds_count",
        "routing_seconds_count",
        "upstream_seconds_count",
    ):
        assert registry.get_sample_value(f"autollm_{series}", labels) == 1
    assert registry.get_sample_value("autollm_duration_seconds_count", labels) == 2
    assert registry.get_sample_value("autollm_active_requests") == 0
    assert registry.get_sample_value("autollm_waiting_requests") == 0

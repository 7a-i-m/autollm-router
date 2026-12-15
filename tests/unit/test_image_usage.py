# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Exercise the provider's aggregate without decoding output items or estimating pixel costs."""

import json
import logging

import pytest

from autollm_router.catalog import load_catalog
from autollm_router.config import Config
from autollm_router.costs import _image_tokens, set_response_cost
from autollm_router.monitoring import Monitor, Trace

USAGE = {
    "input_tokens": 60,
    "input_tokens_details": {"text_tokens": 10, "image_tokens": 50},
    "output_tokens": 40,
    "total_tokens": 100,
}


@pytest.mark.parametrize(
    "override",
    [
        {"input_tokens": -1},
        {"input_tokens": 60.0},
        {"output_tokens": False},
        {"output_tokens": 2**63},
        {"total_tokens": 101},
        {"input_tokens_details": None},
        {"input_tokens_details": {"text_tokens": 60, "image_tokens": 1}},
        {"input_tokens_details": {"text_tokens": True, "image_tokens": 59}},
        {"output_tokens_details": {"image_tokens": 39, "text_tokens": 1}},
        {"output_tokens_details": {"image_tokens": 41}},
        {"cached_tokens": 61},
        {"cached_tokens": 4},  # Ambiguous split between text and image.
        {"cached_tokens_details": {"cached_text_tokens": 11, "cached_image_tokens": 0}},
        {"cached_tokens_details": {"cached_text_tokens": 0, "cached_image_tokens": 51}},
        {"cached_tokens_details": {"cached_text_tokens": True, "cached_image_tokens": 1}},
        {
            "cached_tokens": 6,
            "cached_tokens_details": {"cached_text_tokens": 3, "cached_image_tokens": 4},
        },
    ],
)
def test_inconsistent_or_unpriceable_counts(override):
    assert _image_tokens(USAGE | override) is None


def test_cache_breakdown_and_single_modality():
    assert _image_tokens(USAGE) == (10, 0, 50, 0, 40)
    split = {"cached_text_tokens": 3, "cached_image_tokens": 15}
    assert _image_tokens(USAGE | {"cached_tokens_details": split}) == (7, 3, 35, 15, 40)
    assert _image_tokens(USAGE | {"cached_tokens": 0}) == (10, 0, 50, 0, 40)
    for text in (0, 60):
        details = {"text_tokens": text, "image_tokens": 60 - text}
        counts = _image_tokens(USAGE | {"input_tokens_details": details, "cached_tokens": 9})
        assert counts == ((51, 9, 0, 0, 40) if text else (0, 0, 51, 9, 40))


def test_streamed_item_requires_final_usage_and_logs_only_the_reason(caplog):
    config = Config.model_validate(
        {
            "providers": {"p": {"base_url": "https://api.openai.com/v1"}},
            "decision_model": {"provider": "p", "model": "gpt-6-luna"},
            "models": {"m": {"provider": "p", "model": "gpt-6-luna", "description": "Chat"}},
            "fallback": ["m"],
        }
    )
    catalog = load_catalog()
    trace = Trace(Monitor(config), "responses", selected="m", image_model="gpt-image-2.6-flare")
    trace.observe_usage({"item": {"type": "image_generation_call", "result": "private-bytes"}})
    frame = {"output": [], "usage": {"input_tokens": 1, "output_tokens": 1}}
    assert not set_response_cost(frame, trace, catalog)
    assert "metadata" not in frame
    with caplog.at_level(logging.INFO, logger="autollm_router.monitoring"):
        trace.finish(200)
    assert json.loads(caplog.messages[-1])["image_usage_issue"] == "missing_or_invalid_usage"
    assert "private-bytes" not in caplog.text
    assert trace.image_model not in caplog.text
    assert set_response_cost(frame | {"tool_usage": {"image_gen": USAGE}}, trace, catalog)
    assert trace.image_usage_issue == "cache_unknown"

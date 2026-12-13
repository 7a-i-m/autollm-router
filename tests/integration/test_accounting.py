# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Account for the service tier and the first final usage across Responses polls."""

import json
import logging

import httpx
import pytest

SINGLE = {
    "models": {"one": {"provider": "a", "model": "gpt-6-luna"}},
    "fallback": ["one"],
}
REQUEST = {"model": "auto", "input": "Count the letters."}
FINAL = {"id": "resp_a", "status": "completed", "usage": {"input_tokens": 30, "output_tokens": 5}}


def records(caplog):
    return [
        json.loads(r.getMessage()) for r in caplog.records if r.name == "autollm_router.monitoring"
    ]


def completed_stream(data):
    event = {"type": "response.completed", "response": data}
    return httpx.Response(
        200, text=f"data: {json.dumps(event)}\n\n", headers={"content-type": "text/event-stream"}
    )


@pytest.mark.parametrize("stream", [False, True])
async def test_actual_tier_can_override_auto(service, caplog, stream):
    caplog.set_level(logging.INFO, logger="autollm_router.monitoring")

    def provider(request):
        data = {**FINAL, "service_tier": "priority"}
        return completed_stream(data) if stream else httpx.Response(200, json=data)

    async with service(provider, **SINGLE) as client:
        payload = REQUEST | {"service_tier": "auto", "stream": stream}
        assert (await client.post("/v1/responses", json=payload)).is_success
    (entry,) = records(caplog)
    assert entry["partial"] and entry["usage"][0]["partial"]
    assert entry["usage"][0]["tokens"]["output"] == 5


@pytest.mark.parametrize("mode", ["ordinary", "background", "stream", "cancel"])
async def test_final_usage_counted_once(service, caplog, mode):
    caplog.set_level(logging.INFO, logger="autollm_router.monitoring")
    pending = {"id": "resp_a", "status": "queued", "usage": {"input_tokens": 5, "output_tokens": 0}}

    def provider(request):
        if mode != "ordinary" and request.url.path == "/v1/responses":
            return httpx.Response(200, json=pending)
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json={**FINAL, "status": "cancelled"})
        if "stream" in request.url.params:
            return completed_stream(FINAL)
        return httpx.Response(200, json=FINAL)

    async with service(provider, **SINGLE) as client:
        payload = REQUEST | {"background": mode != "ordinary"}
        assert (await client.post("/v1/responses", json=payload)).is_success
        if mode == "cancel":
            assert (await client.post("/v1/responses/resp_a/cancel")).is_success
        if mode == "stream":
            assert (await client.get("/v1/responses/resp_a?stream=true")).is_success
        for _ in range(2):
            assert (await client.get("/v1/responses/resp_a")).is_success

    entries = records(caplog)
    charged = [e for e in entries if e["cost_usd"] is not None]
    assert charged == [entries[0 if mode == "ordinary" else 1]]
    assert charged[0]["cost_usd"] == pytest.approx((30 * 0.1 + 5 * 0.5) / 1_000_000)
    assert charged[0]["usage"][0]["configuration"] == "one"

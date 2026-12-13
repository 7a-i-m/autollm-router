# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Check which provider usage fields reach clients, logs and metrics."""

import json
import logging

import httpx
import pytest
from conftest import SINGLE

REQUEST = {"model": "auto", "input": "Count the letters."}
USAGE = {"input_tokens": 30, "output_tokens": 5}
FINAL = {"id": "resp_a", "status": "completed", "usage": USAGE}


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
async def test_provider_cost_is_relayed_but_never_tracked(service, caplog, stream):
    caplog.set_level(logging.INFO, logger="autollm_router.monitoring")
    data = FINAL | {"usage": USAGE | {"cost": 1.23}}

    def provider(request):
        return completed_stream(data) if stream else httpx.Response(200, json=data)

    async with service(provider, **SINGLE) as client:
        response = await client.post("/v1/responses", json=REQUEST | {"stream": stream})
        if stream:
            assert response.content == completed_stream(data).content
        else:
            assert response.json() == data
        metrics = (await client.get("/metrics")).text
        assert "autollm_tokens_total" in metrics
        assert "autollm_cost" not in metrics
    (entry,) = records(caplog)
    assert "cost" not in json.dumps(entry)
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
    # The POST may lack final totals. Only the first completed poll can supply them.
    (reported,) = [u for entry in entries for u in entry["usage"] if u["tokens"] is not None]
    assert reported in entries[0 if mode == "ordinary" else 1]["usage"]
    assert reported["configuration"] == "one"
    assert reported["tokens"]["input"] == 30
    assert reported["tokens"]["output"] == 5


@pytest.mark.parametrize("final_usage", [None, USAGE])
async def test_poll_finishes_before_original_stream(service, caplog, final_usage):
    caplog.set_level(logging.INFO, logger="autollm_router.monitoring")

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.created","response":{"id":"resp_a"}}\n\n'
            for _ in range(2):
                assert (await client.get("/v1/responses/resp_a")).json() == FINAL
            yield completed_stream(FINAL | {"usage": final_usage}).content

    def provider(request):
        if request.method == "GET":
            return httpx.Response(200, json=FINAL)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Stream())

    async with service(provider, **SINGLE) as client:
        payload = REQUEST | {"background": True, "stream": True}
        assert (await client.post("/v1/responses", json=payload)).is_success
        assert (await client.get("/v1/responses/resp_a")).is_success

    first, *later = records(caplog)
    (usage,) = first["usage"]
    assert usage["tokens"]["input"] == 30 and usage["tokens"]["output"] == 5
    assert all(not entry["usage"] for entry in later)

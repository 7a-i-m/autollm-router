# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Check the optional cost estimate on final Responses replies."""

import json

import httpx
import pytest
from conftest import SINGLE, choice

MODELS = {
    "one": {"provider": "a", "model": "gpt-6-luna", "description": "Routine."},
    "two": {"provider": "b", "model": "gpt-6.1-terra", "description": "Careful."},
}
CONFIG = {
    "decision_model": {"provider": "a", "model": "gpt-6-luna"},
    "models": MODELS,
    "fallback": ["two", "one"],
    "response_costs": True,
}
REQUEST = {
    "model": "auto",
    "input": "Count the letters.",
    "metadata": {"cost_usd": "999", "client_tag": "kept"},
}
USAGE = {"input_tokens": 23, "output_tokens": 7}


def completed(**fields):
    return {
        "id": "resp_cost",
        "object": "response",
        "status": "completed",
        "usage": USAGE,
        **fields,
    }


async def test_json_prices_decision_generation_tools_and_owns_metadata(service):
    calls = []
    generation = 0

    def handle(request):
        nonlocal generation
        calls.append(str(request.url))
        if request.url.path.endswith("/decisions"):
            return choice()
        assert json.loads(request.content)["metadata"] == {"client_tag": "kept"}
        generation += 1
        if generation == 1:
            return httpx.Response(429, json={"usage": {"input_tokens": 100, "output_tokens": 10}})
        output = [
            {"id": "ws_1", "type": "web_search_call", "status": "completed"},
            {"id": "ws_1", "type": "web_search_call", "status": "completed"},
            {"id": "fs_1", "type": "file_search_call", "status": "completed"},
            {"id": "ws_2", "type": "web_search_call", "status": "searching"},
        ]
        return httpx.Response(
            200,
            json=completed(
                output=output,
                metadata={"cost_usd": "forged", "provider_tag": "kept"},
            ),
            headers={"X-Request-ID": "upstream-1"},
        )

    async with service(handle, **CONFIG) as client:
        response = await client.post("/v1/responses", json=REQUEST)

    assert calls == [
        "https://api.openai.com/v1/decisions",
        "https://api.openai.com/v1/responses",
        "https://api.openai.com/v1/responses",
    ]
    assert response.json()["metadata"] == {
        "provider_tag": "kept",
        "cost_usd": "0.0125742",
    }
    assert response.json()["usage"] == USAGE
    assert response.headers["x-request-id"] == "upstream-1"
    assert int(response.headers["content-length"]) == len(response.content)


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (
            {
                "input_tokens": 100,
                "input_tokens_details": {
                    "cached_tokens": 20,
                    "cache_write_tokens": 30,
                    "cache_write_tokens_details": {
                        "ttl_30m_tokens": 20,
                        "ttl_12h_tokens": 10,
                    },
                },
                "output_tokens": 10,
            },
            "0.0000164",
        ),
        ({"input_tokens": 272_000, "output_tokens": 0}, "0.0272012"),
        ({"input_tokens": 272_001, "output_tokens": 0}, "0.0544014"),
    ],
)
async def test_cache_and_long_context_rates(service, usage, expected):
    def handle(request):
        return (
            choice()
            if request.url.path.endswith("/decisions")
            else httpx.Response(200, json=completed(usage=usage))
        )

    async with service(handle, **CONFIG) as client:
        response = await client.post("/v1/responses", json=REQUEST)
    assert response.json()["metadata"]["cost_usd"] == expected


@pytest.mark.parametrize(
    "case",
    [
        "missing_tool_id",
        "discounted_window",
        "missing_usage",
        "missing_decision_usage",
        "invalid_usage",
        "provisional",
        "configured_tier",
        "reported_tier",
        "decision_provider",
    ],
)
async def test_unknown_rate_context_has_no_quote(service, case):
    config = CONFIG
    if case == "configured_tier":
        config = CONFIG | {
            "models": {**MODELS, "one": {**MODELS["one"], "service_tier": "priority"}}
        }
    elif case == "decision_provider":
        config = CONFIG | {"decision_model": {"provider": "decider", "model": "gpt-6-luna"}}

    def handle(request):
        if request.url.path.endswith("/decisions"):
            if case == "missing_decision_usage":
                return httpx.Response(200, json=choice().json() | {"usage": None})
            return choice()
        fields = {"metadata": {"cost_usd": "forged", "provider_tag": "kept"}}
        if case == "missing_usage":
            fields["usage"] = None
        elif case == "invalid_usage":
            fields["usage"] = {
                "input_tokens": 10,
                "input_tokens_details": {"cached_tokens": 11},
                "output_tokens": 1,
            }
        elif case == "missing_tool_id":
            fields["output"] = [{"type": "file_search_call", "status": "completed"}]
        elif case == "provisional":
            fields["status"] = "in_progress"
        elif case == "reported_tier":
            fields["service_tier"] = "priority"
        return httpx.Response(200, json=completed(**fields))

    body: dict = dict(REQUEST)
    if case == "discounted_window":
        body.update(background=True, background_options={"completion_window": "2h"})
    async with service(handle, **config) as client:
        response = await client.post("/v1/responses", json=body)
    assert response.json()["metadata"] == {"provider_tag": "kept"}


@pytest.mark.parametrize(
    ("endpoint", "enabled"),
    [
        ("responses", False),
        ("chat/completions", True),
    ],
)
async def test_disabled_or_chat_relay_stays_native(service, endpoint, enabled):
    raw = b'{ "metadata": { "cost_usd": "provider" }, "usage": null }\n'
    body = (
        {"messages": [{"role": "user", "content": "x"}]}
        if endpoint.startswith("chat")
        else {"input": "x"}
    )

    def handle(request):
        assert json.loads(request.content)["metadata"] == {"cost_usd": "client"}
        return httpx.Response(200, content=raw, headers={"content-type": "application/json"})

    async with service(handle, **SINGLE, response_costs=enabled) as client:
        response = await client.post(
            "/v1/" + endpoint,
            json={"model": "auto", **body, "metadata": {"cost_usd": "client"}},
        )
    assert response.content == raw


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


async def test_fragmented_stream_resyncs_after_oversize_event(service):
    huge = b": keep\r\nevent: delta\r\ndata: " + b"x" * ((1 << 20) + 1) + b"\r\n\r\n"
    event = {
        "type": "response.completed",
        "response": completed(metadata={"cost_usd": "forged", "provider_tag": "kept"}),
    }
    terminal = (
        b"id: 7\r\nevent: response.completed\r\nretry: 123\r\ndata: "
        + json.dumps(event, separators=(",", ":")).encode()
        + b"\r\n\r\n"
    )

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "x-request-id": "stream-1"},
            stream=Chunks([huge, *(bytes([byte]) for byte in terminal)]),
        )

    async with service(handle, **CONFIG) as client:
        response = await client.post("/v1/responses", json={**REQUEST, "stream": True})

    assert response.content.startswith(huge)
    tail = response.content[len(huge) :]
    assert tail.startswith(b"id: 7\r\nevent: response.completed\r\nretry: 123\r\ndata: ")
    data = next(line[5:].lstrip() for line in tail.splitlines() if line.startswith(b"data:"))
    assert json.loads(data)["response"]["metadata"] == {
        "provider_tag": "kept",
        "cost_usd": "0.000007",
    }
    assert response.headers["x-request-id"] == "stream-1"
    assert response.headers["x-accel-buffering"] == "no"
    assert "content-length" not in response.headers


@pytest.mark.parametrize(
    ("provisional_tier", "terminal_tier", "expected"),
    [
        pytest.param("auto", "default", "0.000007", id="auto-resolved-default"),
        pytest.param("priority", "default", None, id="provisional-priority"),
        pytest.param("auto", "priority", None, id="actual-priority"),
        pytest.param("auto", "auto", None, id="ambiguous-final-auto"),
        pytest.param("auto", None, None, id="ambiguous-final-null"),
        pytest.param("auto", ..., None, id="ambiguous-final-missing"),
    ],
)
@pytest.mark.parametrize("status", ["in_progress", "queued", None])
async def test_stream_prices_only_a_terminally_resolved_standard_tier(
    service, provisional_tier, terminal_tier, expected, status
):
    provisional = {"id": "resp_cost", "service_tier": provisional_tier}
    if status is not None:
        provisional["status"] = status
    terminal_fields = {} if terminal_tier is ... else {"service_tier": terminal_tier}
    events = [
        {"type": "response.created", "response": provisional},
        # An intermediate default without a status cannot confirm the final tier.
        {
            "type": "response.in_progress",
            "response": {"id": "resp_cost", "service_tier": "default"},
        },
        {
            "type": "response.completed",
            "response": completed(
                metadata={"cost_usd": "forged", "provider_tag": "kept"},
                **terminal_fields,
            ),
        },
    ]
    stream = b"".join(
        b"data: " + json.dumps(event, separators=(",", ":")).encode() + b"\n\n" for event in events
    )

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Chunks([stream]),
        )

    async with service(handle, **CONFIG) as client:
        response = await client.post("/v1/responses", json={**REQUEST, "stream": True})

    terminal = json.loads(response.content.split(b"data: ")[-1])["response"]
    assert terminal["metadata"] == {
        "provider_tag": "kept",
        **({"cost_usd": expected} if expected is not None else {}),
    }


@pytest.mark.parametrize("tier", ["default", "auto", "priority", None])
async def test_configured_auto_requires_confirmation_from_the_provider(service, tier):
    models = {**MODELS, "one": {**MODELS["one"], "service_tier": "auto"}}

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        assert json.loads(request.content)["service_tier"] == "auto"
        return httpx.Response(200, json=completed(service_tier=tier, metadata={"cost_usd": "999"}))

    async with service(handle, **(CONFIG | {"models": models})) as client:
        response = await client.post("/v1/responses", json=REQUEST)
    assert response.json()["metadata"] == ({"cost_usd": "0.000007"} if tier == "default" else {})


async def test_custom_catalog_sets_generation_and_tool_prices(service, tmp_path):
    path = tmp_path / "catalog.yaml"
    path.write_text("""
destinations:
  http://localhost:8080/v1:
    tool_prices: {lookup_call: 0.02}
    models:
      custom:
        endpoints: [responses]
        generation: {input: 1.5, output: 3}
""")
    models = {"one": {"provider": "local", "model": "custom", "description": "Lookup."}}

    def handle(request):
        assert "metadata" not in json.loads(request.content)
        output = [{"id": "a", "type": "lookup_call", "status": "completed"}]
        return httpx.Response(200, json=completed(output=output))

    async with service(
        handle, catalog_path=path, models=models, fallback=["one"], response_costs=True
    ) as client:
        body = REQUEST | {"metadata": {"cost_usd": "0"}}
        result = await client.post("/v1/responses", json=body)
    assert result.json()["metadata"] == {"cost_usd": "0.0200555"}

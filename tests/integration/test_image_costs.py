# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Exercise hosted image usage pricing through the local Responses relay."""

import json
import logging

import httpx
import pytest
from conftest import choice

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
IMAGE_MODEL = "gpt-image-2.6-flare"
IMAGE_TOOL = {
    "type": "image_generation",
    "model": IMAGE_MODEL,
    "output_format": "png",
}
REQUEST = {
    "model": "auto",
    "input": "Draw an alpine landscape.",
    "tools": [IMAGE_TOOL],
    "metadata": {"cost_usd": "999", "client_tag": "kept"},
}
BASE_USAGE = {"input_tokens": 23, "output_tokens": 7}


def completed(**fields):
    return {
        "id": "resp_image_cost",
        "object": "response",
        "status": "completed",
        "usage": BASE_USAGE,
        **fields,
    }


def image_call(identifier: str, **fields):
    return {
        "id": identifier,
        "type": "image_generation_call",
        "status": "completed",
        **fields,
    }


def image_usage(
    *,
    text_input: int,
    image_input: int,
    image_output: int,
    cached_text: int | None = None,
    cached_image: int | None = None,
    output_details: bool = True,
):
    usage = {
        "input_tokens": text_input + image_input,
        "input_tokens_details": {
            "text_tokens": text_input,
            "image_tokens": image_input,
        },
        "output_tokens": image_output,
        "total_tokens": text_input + image_input + image_output,
    }
    if cached_text is not None and cached_image is not None:
        usage["cached_tokens"] = cached_text + cached_image
        usage["cached_tokens_details"] = {
            "cached_text_tokens": cached_text,
            "cached_image_tokens": cached_image,
        }
    if output_details:
        usage["output_tokens_details"] = {"text_tokens": 0, "image_tokens": image_output}
    return usage


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


async def test_json_combines_web_and_one_aggregate_for_multiple_image_calls(service, caplog):
    caplog.set_level(logging.INFO, logger="autollm_router.monitoring")
    generation_requests = []
    per_call = [(75, 5, 800), (125, 15, 1_200)]
    aggregate = image_usage(
        text_input=sum(call[0] for call in per_call),
        image_input=sum(call[1] for call in per_call),
        image_output=sum(call[2] for call in per_call),
    )

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        payload = json.loads(request.content)
        generation_requests.append(payload)
        output = [
            image_call("ig_1"),
            image_call("ig_1"),  # A repeated snapshot is not another billable aggregate.
            image_call("ig_2"),
            {"id": "ws_1", "type": "web_search_call", "status": "completed"},
            {"id": "ws_1", "type": "web_search_call", "status": "completed"},
        ]
        return httpx.Response(
            200,
            json=completed(
                output=output,
                tool_usage={
                    # This one provider aggregate already sums both image calls.
                    "image_gen": aggregate,
                    "web_search": {"num_requests": 1},
                },
                metadata={"cost_usd": "forged", "provider_tag": "kept"},
            ),
        )

    async with service(handle, **CONFIG) as client:
        response = await client.post("/v1/responses", json=REQUEST)

    assert generation_requests == [
        {
            **REQUEST,
            "model": "gpt-6-luna",
            "metadata": {"client_tag": "kept"},
        }
    ]
    assert response.json()["metadata"] == {
        "provider_tag": "kept",
        "cost_usd": "0.071167",
    }
    log = next(
        json.loads(r.message) for r in caplog.records if r.name == "autollm_router.monitoring"
    )
    assert log["multiple_image_calls"]
    assert log["image_usage_issue"] == "cache_unknown"
    assert "ig_1" not in caplog.text


@pytest.mark.parametrize(
    ("aggregate", "expected"),
    [
        pytest.param(
            # Shape observed from a real response: optional cache and output details absent.
            image_usage(
                text_input=114,
                image_input=0,
                image_output=5_488,
                output_details=False,
            ),
            "0.165217",
            id="real-shape-no-cache-discount",
        ),
        pytest.param(
            image_usage(
                text_input=100,
                image_input=100,
                image_output=1_000,
                cached_text=20,
                cached_image=30,
            ),
            "0.031052",
            id="detailed-text-and-image-cache",
        ),
    ],
)
async def test_optional_cache_fields_and_detailed_cache_rates(service, aggregate, expected):
    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        return httpx.Response(
            200,
            json=completed(
                output=[image_call("ig_cache")],
                tool_usage={"image_gen": aggregate},
            ),
        )

    async with service(handle, **CONFIG) as client:
        response = await client.post("/v1/responses", json=REQUEST)

    assert response.json()["metadata"]["cost_usd"] == expected


@pytest.mark.parametrize(
    "case",
    [
        "missing_usage",
        "inconsistent_usage",
        "unknown_image_rate",
        "svg_request",
        "svg_usage",
        "unknown_model",
        "zero_usage",
    ],
)
async def test_generated_image_without_complete_known_usage_has_no_quote(service, case):
    tool = dict(IMAGE_TOOL)
    item = image_call("ig_unpriced")
    aggregate = image_usage(text_input=10, image_input=2, image_output=100)
    if case == "inconsistent_usage":
        aggregate["input_tokens"] += 1
    elif case == "unknown_image_rate":
        tool["model"] = "gpt-image-unknown"
    elif case == "unknown_model":
        del tool["model"]
    elif case == "zero_usage":
        aggregate = image_usage(text_input=0, image_input=0, image_output=0)
    elif case == "svg_request":
        tool["output_format"] = "svg"
    elif case == "svg_usage":
        item["svg_usage"] = {"model": "author", "input_tokens": 123, "output_tokens": 456}

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        fields = {
            "output": [item],
            "metadata": {"cost_usd": "forged", "provider_tag": "kept"},
        }
        if case != "missing_usage":
            fields["tool_usage"] = {"image_gen": aggregate}
        return httpx.Response(200, json=completed(**fields))

    async with service(handle, **CONFIG) as client:
        response = await client.post(
            "/v1/responses",
            json={**REQUEST, "tools": [tool]},
        )

    assert response.json()["metadata"] == {"provider_tag": "kept"}


@pytest.mark.parametrize("with_zero_usage", [False, True])
async def test_unused_image_tool_keeps_the_normal_text_quote(service, with_zero_usage):
    unknown_but_unused = {**IMAGE_TOOL, "model": "gpt-image-unknown"}

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        payload = json.loads(request.content)
        assert payload["tools"] == [unknown_but_unused]
        assert payload["metadata"] == {"client_tag": "kept"}
        extra = {}
        if with_zero_usage:
            extra["tool_usage"] = {
                "image_gen": image_usage(text_input=0, image_input=0, image_output=0)
            }
        return httpx.Response(
            200,
            json=completed(
                **extra,
                output=[
                    {
                        "id": "msg_text",
                        "type": "message",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "No image needed."}],
                    }
                ],
                metadata={"cost_usd": "forged", "provider_tag": "kept"},
            ),
        )

    async with service(handle, **CONFIG) as client:
        response = await client.post(
            "/v1/responses",
            json={**REQUEST, "tools": [unknown_but_unused]},
        )

    assert response.json()["metadata"] == {
        "provider_tag": "kept",
        "cost_usd": "0.000007",
    }


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
async def test_large_image_terminal_frame_is_priced_in_json_and_32_mib_sse(service, stream):
    result = "A" * ((1 << 20) + 4096)
    frame = completed(
        service_tier="default",
        output=[image_call("ig_large", result=result)],
        tool_usage={
            "image_gen": image_usage(
                text_input=114,
                image_input=0,
                image_output=5_488,
                output_details=False,
            )
        },
        metadata={"cost_usd": "forged", "provider_tag": "kept"},
    )
    raw_event = (
        b"event: response.completed\r\ndata: "
        + json.dumps(
            {"type": "response.completed", "response": frame},
            separators=(",", ":"),
        ).encode()
        + b"\r\n\r\n"
    )
    assert len(raw_event) > 1 << 20

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        payload = json.loads(request.content)
        assert payload["tools"] == [IMAGE_TOOL]
        assert payload.get("stream", False) is stream
        if not stream:
            return httpx.Response(200, json=frame)
        pending = completed(status="in_progress", usage=None, service_tier="auto")
        start = b"".join(
            b"data: " + json.dumps({"type": kind, "response": pending}).encode() + b"\r\n\r\n"
            for kind in ("response.created", "response.in_progress")
        )
        cut = len(raw_event) // 3
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Chunks([start, raw_event[:cut], raw_event[cut : cut * 2], raw_event[cut * 2 :]]),
        )

    async with service(handle, **CONFIG, max_sse_event_mib=32) as client:
        response = await client.post(
            "/v1/responses",
            json={**REQUEST, **({"stream": True} if stream else {})},
        )

    if stream:
        events = [
            json.loads(line[5:])
            for line in response.content.splitlines()
            if line.startswith(b"data:")
        ]
        assert [event["type"] for event in events] == [
            "response.created",
            "response.in_progress",
            "response.completed",
        ]
        assert all("metadata" not in event["response"] for event in events[:-1])
        returned = events[-1]["response"]
    else:
        returned = response.json()
    assert returned["output"][0]["result"] == result
    assert returned["metadata"] == {
        "provider_tag": "kept",
        "cost_usd": "0.165217",
    }

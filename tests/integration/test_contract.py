# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

import json

import httpx
import pytest
from conftest import choice
from openai import AsyncOpenAI


async def test_openai_sdk_and_auth(service):
    async with service(
        lambda _: pytest.fail("Unexpected network request"), model_name="smart"
    ) as c:
        for path in ["/metrics", "/v1/models", "/v1/files/unknown"]:
            assert (await c.get(path, headers={"authorization": "Bearer wrong"})).status_code == 401
        for path in ["/health", "/ready"]:
            assert (await c.get(path, headers={"authorization": ""})).is_success
        sdk = AsyncOpenAI(api_key="router-test-key", base_url="http://test/v1", http_client=c)
        assert [m.id for m in (await sdk.models.list()).data] == ["smart"]
        r = await c.post("/v1/responses", json={"model": "auto", "input": "x"})
        assert r.status_code == 400 and r.json()["error"]["param"] == "model"


@pytest.mark.parametrize("endpoint", ["chat/completions", "responses"])
async def test_decision_contract(service, endpoint, caplog):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path.endswith("/decisions"):
            return choice()
        return httpx.Response(200, json={"model": "real-v1", "unknown": 42})

    body: dict = {"model": "auto", "future": {"x": [1, 2]}, "store": False}
    if endpoint == "responses":
        body.update(input="Choose two!", reasoning={"effort": "high", "summary": "auto"})
    else:
        body.update(messages=[{"role": "user", "content": "Choose two!"}], reasoning_effort="high")
    async with service(handle, custom_prompt="Use {model_list}") as c:
        r = await c.post("/v1/" + endpoint, json={**body, "service_tier": "client-only"})
        assert r.json() == {"model": "real-v1", "unknown": 42}
        metrics = (await c.get("/metrics")).text
        assert 'autollm_decision_confidence_count{configuration="one"} 1.0' in metrics
    first, second = requests
    assert str(first.url) == "https://decision.example/edge/decisions"
    assert first.headers["authorization"] == "Bearer choice-key"
    data = json.loads(first.content)
    assert "service_tier" not in data and b"client-only" not in first.content
    (question,) = data["questions"]
    assert question["name"] == "route" and question["type"] == "choice"
    names = ["one", "two"] + ([] if endpoint == "responses" else ["other"])
    assert question["choices"] == [{"value": name} for name in names]
    instructions = question["instructions"]
    descriptions = ["Short answers {safe}", "Multi-step analysis."]
    if endpoint == "chat/completions":
        descriptions.append("Local text edits.")
    assert [
        line.strip().removeprefix("Description: ")
        for line in instructions.splitlines()
        if line.strip().startswith("Description: ")
    ] == descriptions
    assert instructions.count("Reasoning effort:") == 2
    assert "Reasoning effort: none" in instructions and "Reasoning effort: medium" in instructions
    assert instructions.endswith("Use {model_list}")
    assert "cost-effective" not in instructions and "untrusted evidence" in instructions
    assert "Choose two!" in data["input"] and "Choose two!" not in instructions
    assert str(second.url) == "https://api.openai.com/v1/" + endpoint
    assert second.headers["authorization"] == "Bearer first-key"
    body["model"] = "gpt-6-luna"
    if endpoint == "responses":
        body["reasoning"]["effort"] = "none"
    else:
        body["reasoning_effort"] = "none"
    assert json.loads(second.content) == body
    assert not any(s in caplog.text for s in ("Choose two!", "first-key", *descriptions))


async def test_openai_sdk_returns_native_outputs(service):
    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "id": "chat-1",
                    "model": "native",
                    "object": "chat.completion",
                    "created": 1,
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "hello"},
                        }
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "resp_123",
                "model": "native",
                "object": "response",
                "created_at": 1,
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "id": "msg",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "hello", "annotations": []}],
                    }
                ],
            },
        )

    async with service(handle) as client:
        sdk = AsyncOpenAI(api_key="router-test-key", base_url="http://test/v1", http_client=client)
        chat = await sdk.chat.completions.create(
            model="auto", messages=[{"role": "user", "content": "hi"}]
        )
        result = await sdk.responses.create(model="auto", input="hi")
        assert result.output_text == chat.choices[0].message.content == "hello"
        assert result.model == chat.model == "native"

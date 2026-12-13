# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Explicitly paid tests using synthetic inputs and disposable OpenAI resources."""

import json
import secrets
from pathlib import Path

import httpx
import pytest
from dotenv import load_dotenv

from autollm_router.api import create_app
from autollm_router.catalog import load_catalog
from autollm_router.config import load_config

pytestmark = pytest.mark.live


@pytest.fixture
async def live(monkeypatch, request):
    load_dotenv(".env")
    key = secrets.token_hex(32)
    monkeypatch.setenv("AUTOLLM_API_KEY", key)
    catalog = load_catalog()
    config = load_config(Path("autollm.example.yaml"), catalog)
    if "interpreter" in request.fixturenames:
        config.models = {
            "lowcost": config.models["lowcost"].model_copy(update={"reasoning_effort": "low"})
        }
        config.fallback = ["lowcost"]
    app = create_app(config, catalog)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://router/v1/",
            headers={"authorization": f"Bearer {key}"},
        ) as client,
    ):
        yield client


async def test_decisions_and_generation(live):
    text = "Reply with just OK."
    diagnostic = await live.post("route", json={"model": "auto", "input": text})
    assert diagnostic.is_success and not diagnostic.json()["fallbacks"]
    for endpoint, fields in (
        (
            "chat/completions",
            {"messages": [{"role": "user", "content": text}], "max_completion_tokens": 128},
        ),
        ("responses", {"input": text, "stream": True, "max_output_tokens": 128}),
    ):
        response = await live.post(endpoint, json={"model": "auto", "store": False, **fields})
        assert response.is_success
        if endpoint == "responses":
            assert "response.completed" in response.text
        else:
            assert response.json()["choices"][0]["message"]["content"]


@pytest.fixture
async def interpreter(live):
    # A single known candidate keeps tool-test cost bounded.
    result = await live.post(
        "files",
        data={"purpose": "user_data"},
        files={"file": ("test.csv", b"x,y\n1,8\n2,12\n", "text/csv")},
    )
    assert result.is_success
    fid = result.json()["id"]
    containers = set()
    try:
        yield live, fid, containers
    finally:
        for cid in containers:
            deleted = await live.delete(f"containers/{cid}")
            assert deleted.status_code in (200, 204, 404)
        assert (await live.delete(f"files/{fid}")).is_success


def completed(response: httpx.Response) -> dict:
    assert response.is_success
    for line in response.text.splitlines():
        if line.startswith("data: {"):
            event = json.loads(line[6:])
            if event["type"] == "response.completed":
                return event["response"]
    pytest.fail("Missing response.completed")


async def test_interpreter_chart_and_reuse(interpreter):
    client, fid, containers = interpreter

    async def run(container, text, stream):
        response = await client.post(
            "responses",
            json={
                "model": "auto",
                "input": text,
                "store": False,
                "max_output_tokens": 2048,
                "tools": [{"type": "code_interpreter", "container": container}],
                "tool_choice": {"type": "code_interpreter"},
                "stream": stream,
            },
        )
        assert response.is_success
        data = completed(response) if stream else response.json()
        calls = [item for item in data["output"] if item["type"] == "code_interpreter_call"]
        containers.update(call["container_id"] for call in calls)
        assert calls and all(c["status"] == "completed" for c in calls)
        return data["output"]

    output = await run(
        {"type": "auto", "file_ids": [fid]},
        "Use Python to read the attached CSV, plot y versus x to /mnt/data/chart.png and provide a download link to chart.png.",
        True,
    )
    citation = next(
        a
        for item in output
        for part in item.get("content", [])
        for a in part.get("annotations", [])
        if a["type"] == "container_file_citation"
    )
    cid = citation["container_id"]
    assert cid in containers
    download = await client.get(f"containers/{cid}/files/{citation['file_id']}/content")
    assert download.content.startswith(b"\x89PNG")
    await run(cid, "With Python confirm /mnt/data/chart.png exists and report its size.", False)
    assert containers == {cid}


async def test_interpreter_explicit_container(interpreter):
    client, fid, containers = interpreter
    response = await client.post(
        "containers", json={"name": "autollm-synthetic", "memory_limit": "1g", "file_ids": [fid]}
    )
    assert response.is_success
    cid = response.json()["id"]
    containers.add(cid)
    listing = await client.get(f"containers/{cid}/files")
    assert listing.is_success and listing.json()["data"]


async def test_short_expiry(interpreter):
    """Wait for an explicitly short expiry, without polling or refreshing the session."""
    import asyncio

    client, fid, containers = interpreter
    response = await client.post(
        "containers",
        json={
            "name": "autollm-expiration",
            "file_ids": [fid],
            "expires_after": {"anchor": "last_active_at", "minutes": 1},
        },
    )
    assert response.is_success
    cid = response.json()["id"]
    containers.add(cid)
    await asyncio.sleep(90)
    result = await client.post(
        "responses",
        json={
            "model": "auto",
            "store": False,
            "input": "Use Python to print 1.",
            "tools": [{"type": "code_interpreter", "container": cid}],
            "tool_choice": {"type": "code_interpreter"},
            "max_output_tokens": 128,
        },
    )
    assert result.status_code in (400, 404, 410) and "error" in result.json()

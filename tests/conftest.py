# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import httpx
import pytest
import yaml

from autollm_router.api import create_app
from autollm_router.catalog import load_catalog
from autollm_router.config import load_config

SINGLE = {
    "models": {"one": {"provider": "a", "model": "gpt-6-luna", "description": "Short answers."}},
    "fallback": ["one"],
}


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOLLM_API_KEY", "router-test-key")
    monkeypatch.setenv("FIRST", "first-key")
    monkeypatch.setenv("SECOND", "second-key")
    monkeypatch.setenv("DECIDER", "choice-key")
    spec = {
        "providers": {
            "a": {"base_url": "https://api.openai.com/v1/", "api_key_env": "FIRST"},
            "b": {"base_url": "https://api.openai.com/v1", "api_key_env": "SECOND"},
            "local": {"base_url": "http://localhost:8080/v1"},
            "decider": {"base_url": "https://decision.example/edge", "api_key_env": "DECIDER"},
        },
        "decision_model": {"provider": "decider", "model": "gpt-6-luna"},
        "models": {
            "one": {
                "provider": "a",
                "model": "gpt-6-luna",
                "reasoning_effort": "none",
                "description": "Short answers {safe}",
            },
            "two": {
                "provider": "b",
                "model": "gpt-6.2-sol",
                "reasoning_effort": "medium",
                "description": "Multi-step analysis.",
            },
            "other": {
                "provider": "local",
                "model": "unknown",
                "description": "Local text edits.",
            },
        },
        "fallback": ["two", "other"],
    }

    @asynccontextmanager
    async def client(
        handler, *, catalog_path=None, **overrides
    ) -> AsyncGenerator[httpx.AsyncClient]:
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(spec | overrides, sort_keys=False))
        catalog = load_catalog(catalog_path)
        transport = (
            handler
            if isinstance(handler, httpx.AsyncBaseTransport)
            else httpx.MockTransport(handler)
        )
        app = create_app(load_config(path, catalog), catalog, transport)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": "Bearer router-test-key"},
            ) as session,
        ):
            yield session

    return client


def choice(name="one", confidence=0.1):
    return httpx.Response(
        200,
        json={
            "answers": [
                {
                    "type": "choice",
                    "name": "route",
                    "choice": name,
                    "confidence": confidence,
                    "probabilities": [{"value": name, "probability": 0.5}],
                }
            ],
            "usage": {"input_tokens": 12, "output_tokens": 0},
        },
    )

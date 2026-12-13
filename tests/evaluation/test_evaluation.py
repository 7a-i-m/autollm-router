# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

import json
from pathlib import Path

import httpx
import pytest
import yaml
from pydantic import TypeAdapter

from autollm_router.catalog import Catalog, load_catalog
from autollm_router.config import Config

from .evaluate import Case, evaluate, summary


async def test_evaluation(monkeypatch):
    monkeypatch.setenv("AUTOLLM_API_KEY", "test-service")
    descriptions = {"cheap": "Simple edits.", "standard": "Code review.", "advanced": "Proofs."}
    fixed = list(descriptions)
    base = "https://synthetic.test/v1"
    config = Config.model_validate(
        {
            "providers": {"sim": {"base_url": base}},
            "decision_model": {"provider": "sim", "model": "cheap"},
            "models": {
                n: {"provider": "sim", "model": n, "description": text}
                for n, text in descriptions.items()
            },
            "fallback": fixed,
        }
    )
    catalog = Catalog.model_validate(
        {
            "destinations": {
                base: {
                    "models": {
                        n: {
                            "endpoints": (
                                ["chat/completions"]
                                if i == 3
                                else ["chat/completions", "responses"]
                            ),
                            "generation": {"input": i, "output": i},
                            "decision": {"input": 0.1, "output": 0},
                        }
                        for i, n in enumerate(fixed, 1)
                    },
                }
            },
        }
    )
    cases = TypeAdapter(list[Case]).validate_python(
        yaml.safe_load(Path(__file__).with_name("smoke.yaml").read_text())
    )
    prompts = {
        c.payload["input"]
        if c.endpoint == "responses"
        else c.payload["messages"][-1]["content"]: c.expected
        for c in cases
    }

    def simulate(request: httpx.Request):
        body = json.loads(request.content)
        usage = {
            "input_tokens": 10,
            "output_tokens": 10,
            "output_tokens_details": {"reasoning_tokens": 8},
        }
        if request.url.path.endswith("/decisions"):
            return httpx.Response(
                200,
                json={
                    "answers": [{"name": "route", "type": "choice", "choice": "cheap"}],
                    "usage": usage,
                },
            )
        prompt = body["input"] if "input" in body else body["messages"][-1]["content"]
        answer = "incorrect" if body["model"] == "cheap" else prompts[prompt]
        data = (
            {"output": [{"content": [{"type": "output_text", "text": answer}]}]}
            if "input" in body
            else {"choices": [{"message": {"content": answer}}]}
        )
        return httpx.Response(200, json={**data, "usage": usage, "model": body["model"]})

    rows = await evaluate(config, catalog, cases, fixed, httpx.MockTransport(simulate))
    report = summary(rows, fixed, "standard")
    assert report["direct"]["attempts"] == {"decision": len(cases), "generation": len(cases)}
    assert report["fixed"]["advanced"]["incompatible"] == 3
    assert report["under_routing_fraction"]["estimate"] == 1
    assert report["quality_loss_points"]["bootstrap_95"] == [100, 100]
    assert report["savings_fraction"]["estimate"] == pytest.approx(1 - 21 / 40)
    assert report["oracle"]["mean_priced_usd"] == pytest.approx(0.00004)

    rows[0]["standard"]["cost"] = None
    report = summary(rows, fixed, "standard")
    assert report["savings_fraction"]["cases"] == len(cases) - 1
    assert report["oracle"]["priced_cases"] == len(cases) - 1


@pytest.mark.parametrize("status", ["completed", "failed", "incomplete"])
async def test_grade_only_completed_messages(monkeypatch, status):
    monkeypatch.setenv("AUTOLLM_API_KEY", "test-service")
    model = {"provider": "sim", "model": "gpt-6-luna"}
    config = Config.model_validate(
        {
            "providers": {"sim": {"base_url": "https://api.openai.com/v1"}},
            "decision_model": model,
            "models": {"only": {**model, "description": "Arithmetic."}},
            "fallback": ["only"],
        }
    )

    def simulate(request):
        output = [
            {"type": "reasoning", "content": None, "summary": []},
            {"type": "message", "content": [{"type": "output_text", "text": "42"}]},
        ]
        return httpx.Response(200, json={"output": output, "status": status})

    cases = [Case(id="math", payload={"input": "6*7"}, expected="42")]
    rows = await evaluate(config, load_catalog(), cases, ["only"], httpx.MockTransport(simulate))
    assert rows[0][None]["score"] == (100 if status == "completed" else 0)

# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""One Decisions choice, with a separate projection of untrusted evidence."""

import asyncio
import hashlib
import json
from pathlib import Path
from time import monotonic
from typing import Any

import httpx

from .config import Config
from .monitoring import Trace
from .provider import Error, Provider, error_usage, read_limited

TEMPLATE = Path(__file__).with_name("router_prompt.txt").read_text(encoding="utf-8")
BUDGET = 8192 * 3  # Approximate UTF-8 bytes per token, independent of the generation payload.
DECISION_TIMEOUT = 2.0


def prompt(config: Config, eligible: list[str]) -> str:
    entries = []
    for name in eligible:
        model = config.models[name]
        lines = [f"- {name}:", f"  Provider: {model.provider}", f"  Model: {model.model}"]
        if model.reasoning_effort:
            lines.append("  Reasoning effort: " + model.reasoning_effort)
        if model.description and model.description.strip():
            lines.append("  Description: " + model.description)
        entries.append("\n".join(lines))
    return TEMPLATE.format(
        model_list="\n\n".join(entries), custom_prompt=config.custom_prompt.strip()
    ).rstrip()


def evidence(payload: dict) -> str | None:
    """Keep the latest task first. Only project text and allowlisted descriptors."""
    messages = payload.get("messages", payload.get("input", []))
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    if not isinstance(messages, list):
        raise Error("Expected messages or input")
    parts: list[str] = []
    remaining = BUDGET

    def add(role: str, text: object, limit: int) -> None:
        nonlocal remaining
        if not isinstance(text, str) or not text.strip() or remaining < 16:
            return
        snippet = (role + ": " + text[:limit] + "\n").encode()[: min(remaining, limit)]
        parts.append(snippet.decode(errors="ignore"))
        remaining -= len(snippet)

    def message(item: dict) -> None:
        role = str(item.get("role", "input"))[:32]
        content = item.get("content", item.get("text"))
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") in ("text", "input_text", "output_text"):
                        add(role, part.get("text"), 16384)
                    else:
                        add("attachment", part.get("type"), 64)
        else:
            add(role, content, 16384)

    items = [x for x in reversed(messages) if isinstance(x, dict)]
    latest = next((x for x in items if x.get("role") == "user"), None)
    if latest:
        message(latest)
    add("instructions", payload.get("instructions"), 4096)
    for tool in payload.get("tools") or []:
        if isinstance(tool, dict):
            add("tool", tool.get("type"), 80)
            if tool.get("type") == "function":
                fn = tool.get("function", tool)
                if isinstance(fn, dict):
                    add("name", fn.get("name"), 128)
                    add("description", fn.get("description"), 1024)
    for item in items:
        if remaining < 16:
            break
        if item is not latest:
            message(item)
    if not any(
        part
        for part in parts
        if not part.startswith(("attachment:", "tool:", "name:", "description:"))
    ):
        return None
    return "".join(parts)


def probabilities(answer: dict, eligible: list[str]) -> dict[str, float] | None:
    result = {}
    values = answer.get("probabilities")
    if isinstance(values, list):
        for entry in values:
            if isinstance(entry, dict) and entry.get("value") in eligible:
                value = entry.get("probability")
                if type(value) in (float, int) and 0 <= value <= 1:
                    result[entry["value"]] = value
    return result or None


async def decide(
    provider: Provider, eligible: list[str], payload: dict, trace: Trace
) -> tuple[str | None, str]:
    data = evidence(payload)
    if not data:
        return None, "missing_context"
    config = provider.config
    model = config.decision_model
    instructions = prompt(config, eligible)
    trace.prompt_hash = hashlib.sha256(instructions.encode()).hexdigest()[:16]
    question = {
        "name": "route",
        "type": "choice",
        "instructions": instructions,
        "choices": [{"value": name} for name in eligible],
    }
    started = monotonic()
    answer: dict[str, Any] = {}
    selected = None
    usage = None
    try:
        async with asyncio.timeout(DECISION_TIMEOUT):
            response = await provider.send(
                model.provider,
                "decisions",
                payload={"model": model.model, "questions": [question], "input": data},
            )
            try:
                body = await read_limited(response, 1 << 20)
                if not response.is_success:
                    usage = error_usage(body)
                    if response.is_client_error and response.status_code not in (408, 429):
                        raise Error("Decision provider rejected the request", response.status_code)
                    return None, "decision_http_error"
                result = json.loads(body)
            finally:
                await response.aclose()
        if isinstance(result, dict):
            usage = result.get("usage")
            answers = result.get("answers")
            if isinstance(answers, list):
                if any(isinstance(a, dict) and a.get("type") == "refusal" for a in answers):
                    raise Error("Decision provider refused this request", 400)
                matches = [a for a in answers if isinstance(a, dict) and a.get("name") == "route"]
                if (
                    len(matches) == 1
                    and matches[0].get("type") == "choice"
                    and matches[0].get("choice") in eligible
                ):
                    answer = matches[0]
                    selected = answer["choice"]
                    return selected, ""
        return None, "invalid_decision"
    except (TimeoutError, httpx.TimeoutException):
        return None, "decision_timeout"
    except Error as exc:
        if exc.status < 500:
            raise
        return None, "decision_error"
    except (httpx.HTTPError, ValueError, RecursionError):
        return None, "decision_error"
    finally:
        trace.decision_time = monotonic() - started
        trace.decision(selected, answer.get("confidence"), probabilities(answer, eligible))
        trace.record_usage("decision", usage)

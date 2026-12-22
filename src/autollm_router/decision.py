# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Ask OpenAI Decisions to select one eligible configuration by name.

Administrator policy and candidate descriptions go in the question. Client
content goes in a separate, size-limited input so it cannot change the template
or add choices. The original payload remains available for generation.
"""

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

# The text file is sent to the model after substitution. Keep developer comments here.
TEMPLATE = Path(__file__).with_name("router_prompt.txt").read_text(encoding="utf-8")
if "{model_list}" not in TEMPLATE or "{custom_prompt}" not in TEMPLATE:
    raise ValueError("Invalid internal router prompt")

# Approximate 8,192 tokens at three UTF-8 bytes each without running a tokenizer.
BUDGET = 8192 * 3
DECISION_TIMEOUT = 5.0


def prompt(config: Config, eligible: list[str]) -> str:
    """Render the trusted routing instructions in the order of eligible YAML entries."""
    entries = []
    for name in eligible:
        model = config.models[name]
        lines = [f"- {name}:", f"  Provider: {model.provider}", f"  Model: {model.model}"]
        if model.reasoning_effort:
            lines.append("  Reasoning effort: " + model.reasoning_effort)
        if model.service_tier:
            lines.append("  Service tier: " + model.service_tier)
        lines.append("  Description: " + model.description)
        entries.append("\n".join(lines))
    # One formatting pass keeps braces inside descriptions and policy text literal.
    return TEMPLATE.format(
        model_list="\n\n".join(entries), custom_prompt=config.custom_prompt.strip()
    ).rstrip()


def evidence(payload: dict) -> str | None:
    """Build a bounded description of the task for the decision provider.

    Spend the byte budget on the latest user message first, then instructions,
    tools and recent history. A file-only turn needs a compatible fallback.
    """
    messages = payload.get("messages", payload.get("input", []))
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]
    if not isinstance(messages, list):
        raise Error("Expected messages or input")
    parts: list[str] = []
    remaining = BUDGET

    def add(role: str, text: object, limit: int) -> None:
        """Append one labeled snippet within its own byte limit and the shared budget."""
        nonlocal remaining
        if not isinstance(text, str) or not text.strip() or remaining < 16:
            return
        # Slice characters before encoding to bound temporary allocations.
        # The byte cut can split the final UTF-8 character, which decoding drops.
        snippet = (role + ": " + text[:limit] + "\n").encode()[: min(remaining, limit)]
        parts.append(snippet.decode(errors="ignore"))
        remaining -= len(snippet)

    def message(item: dict) -> None:
        """Copy text and attachment types while omitting attachment bytes and URLs."""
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
        # Prior turns and system instructions cannot reveal the contents of an
        # attachment. Require task text from this turn before adding context.
        if not any(part.startswith("user:") for part in parts):
            return None
    add("instructions", payload.get("instructions"), 4096)
    for tool in payload.get("tools") or []:
        if isinstance(tool, dict):
            add("tool", tool.get("type"), 80)
            if tool.get("type") == "function":
                # Chat nests the function definition. Responses puts its fields
                # on the tool itself. Other tools may contain private credentials.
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
    """Keep valid per-choice probabilities for telemetry only."""
    result = {}
    values = answer.get("probabilities")
    if isinstance(values, list):
        for entry in values:
            if isinstance(entry, dict) and entry.get("value") in eligible:
                value = entry.get("probability")
                # Exact types exclude JSON booleans, which Python treats as integers.
                if type(value) in (float, int) and 0 <= value <= 1:
                    result[entry["value"]] = value
    return result or None


async def decide(
    provider: Provider, eligible: list[str], payload: dict, trace: Trace
) -> tuple[str | None, str]:
    """Return the chosen name and an empty reason, or None and a fallback cause.

    A timeout, missing context or invalid answer lets the router use its fallback
    list. Explicit refusals and non-retryable client errors stop the request.
    """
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
    rejection = None
    try:
        # The routing deadline covers both receiving headers and reading the body.
        async with asyncio.timeout(DECISION_TIMEOUT):
            response = await provider.send(
                model.provider,
                "decisions",
                payload={"model": model.model, "questions": [question], "input": data},
            )
            # A failed read of optional usage must never turn a known 4xx
            # rejection into permission to send the request for generation.
            if response.is_client_error and response.status_code not in (408, 429):
                rejection = Error("Decision provider rejected the request", response.status_code)
            try:
                body = await read_limited(response, 1 << 20)
                if not response.is_success:
                    usage = error_usage(body)
                    if rejection:
                        raise rejection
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
                # Require one unambiguous answer to our named question. Even a
                # high-confidence answer cannot select an excluded configuration.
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
        reason = "decision_timeout"
    except Error as exc:
        if exc.status < 500:
            raise
        reason = "decision_error"
    except (httpx.HTTPError, ValueError, RecursionError):
        reason = "decision_error"
    finally:
        trace.decision_time = monotonic() - started
        trace.decision(selected, answer.get("confidence"), probabilities(answer, eligible))
        trace.record_usage("decision", usage)
    if rejection:
        raise rejection
    return None, reason

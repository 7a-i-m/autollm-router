# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Choose a named configuration, then send the original API request through it.

The diagnostic endpoint stops after `route`. Generation also calls `generate`
with the same eligible names so a retry respects every original constraint.
"""

from time import monotonic

import httpx

from .affinity import Affinity
from .catalog import Catalog
from .config import Model
from .decision import decide
from .monitoring import Trace
from .provider import Error, Provider, error_usage, read_limited


def _apply_setting(body: dict, key: str, value: str | None) -> None:
    """Use only the configured value. Omit the field to request the provider default."""
    if value is None:
        body.pop(key, None)
    else:
        body[key] = value


def rewrite(payload: dict, endpoint: str, model: Model) -> dict:
    """Apply the candidate's model, tier and effort to a fresh copy for each attempt."""
    result = {**payload, "model": model.model}
    _apply_setting(result, "service_tier", model.service_tier)
    effort = model.reasoning_effort
    if endpoint == "chat/completions":
        _apply_setting(result, "reasoning_effort", effort)
    elif effort is not None or isinstance(payload.get("reasoning"), dict):
        # Copy the nested object too. A fallback starts from the same original
        # payload and must preserve sibling fields such as reasoning.summary.
        reasoning = dict(payload.get("reasoning") or {})
        _apply_setting(reasoning, "effort", effort)
        result["reasoning"] = reasoning
    return result


async def route(
    provider: Provider,
    catalog: Catalog,
    affinity: Affinity,
    payload: dict,
    endpoint: str,
    trace: Trace,
) -> list[str]:
    """Set `trace.selected` to the chosen name and return all eligible names.

    The catalog checks technical compatibility. Affinity can narrow the choices
    to a provider or a particular configuration. Only a choice between multiple
    eligible configurations needs the decision model.
    """
    config = provider.config
    if payload.get("model") != config.model_name:
        raise Error("Unknown virtual model", param="model")
    if endpoint == "chat/completions" and not isinstance(payload.get("messages"), list):
        raise Error("Expected a messages array", param="messages")
    if (
        endpoint == "responses"
        and not isinstance(payload.get("input"), (str, list))
        and not (
            payload.get("previous_response_id")
            or payload.get("conversation")
            or payload.get("prompt")
        )
    ):
        raise Error("Expected input", param="input")
    if payload.get("reasoning") is not None and not isinstance(payload["reasoning"], dict):
        raise Error("Expected a reasoning object", param="reasoning")
    if payload.get("tools") is not None and not isinstance(payload["tools"], list):
        raise Error("Expected a tools array", param="tools")
    started = monotonic()
    # Resolve references first so unknown ownership fails before task text
    # could be sent to the decision provider.
    owner = affinity.constraints(payload)
    excluded = catalog.exclusions(config, endpoint, payload)
    if owner:
        for name, model in config.models.items():
            if owner.provider != model.provider or (
                owner.configuration and owner.configuration != name
            ):
                excluded[name] = "resource_affinity"
    trace.excluded = excluded
    eligible = [name for name in config.models if name not in excluded]
    trace.filtering = monotonic() - started
    if not eligible:
        raise Error(
            "No compatible model configuration: " + ", ".join(sorted(set(excluded.values())))
        )
    if len(eligible) == 1:
        trace.selected = eligible[0]
    else:
        choice, reason = await decide(provider, eligible, payload, trace)
        if choice is None:
            # Honor the administrator's fallback order, which can differ from
            # the order of options shown to the decision model.
            trace.fallback(reason)
            choice = next((n for n in config.fallback if n in eligible), None)
            if choice is None:
                raise Error("No compatible fallback after decision failure", 502)
        trace.selected = choice
    trace.routing = monotonic() - started
    return eligible


async def generate(
    provider: Provider, endpoint: str, payload: dict, eligible: list[str], trace: Trace
) -> httpx.Response:
    """Open the generation response with at most one safe alternative attempt.

    Once returned, the caller owns the response stream and must close it.
    A failure during streaming can never trigger another generation here.
    """
    config = provider.config
    if endpoint == "responses" and config.response_costs:
        # The provider reports a single image usage aggregate. Only a single
        # explicit model gives us an unambiguous price after releasing the body.
        images = [
            tool
            for tool in payload.get("tools") or ()
            if isinstance(tool, dict) and tool.get("type") == "image_generation"
        ]
        if len(images) == 1 and isinstance(image_model := images[0].get("model"), str):
            trace.image_model = image_model
            trace.svg_output = images[0].get("output_format") == "svg"
        options = payload.get("background_options")
        if isinstance(options, dict) and options.get("completion_window") not in (None, "soonest"):
            trace.nonstandard_pricing = True
        # Reserve the price field before any attempt, including a possible retry.
        metadata = payload.get("metadata")
        if isinstance(metadata, dict) and "cost_usd" in metadata:
            payload = dict(payload)
            clean = {key: value for key, value in metadata.items() if key != "cost_usd"}
            if clean:
                payload["metadata"] = clean
            else:
                del payload["metadata"]
    name = trace.selected
    assert name is not None
    fallback = next((n for n in config.fallback if n in eligible and n != name), None)
    while True:
        usage = None
        model = config.models[name]
        trace.selected = name
        trace.provider = model.provider
        try:
            response = await provider.send(
                model.provider, endpoint, payload=rewrite(payload, endpoint, model)
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            # Connection setup failed before sending the request. Read or write
            # failures are ambiguous because the provider may have started work.
            if not fallback:
                raise
            cause = "generation_connect"
        else:
            if response.status_code != 429 or not fallback:
                return response
            try:
                usage = error_usage(await read_limited(response))
            finally:
                await response.aclose()
            cause = "generation_429"
        # Attribute any reported usage to the failed attempt before changing
        # trace.selected. Clearing fallback prevents a third attempt.
        trace.record_usage("generation", usage)
        trace.fallback(cause)
        name, fallback = fallback, None

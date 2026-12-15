# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Estimate the cost of a Responses request from the administrator's catalog."""

from decimal import Decimal

from .catalog import MILLION, Catalog
from .monitoring import Trace, _count, _tokens


def _image_tokens(usage: dict) -> tuple[int, int, int, int, int] | None:
    """Partition image_gen tokens into text, cached text, image, cached image and output."""
    inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
    details = usage.get("input_tokens_details")
    if not isinstance(details, dict) or not _count(inputs) or not _count(outputs):
        return None
    text, image = details.get("text_tokens"), details.get("image_tokens")
    if not _count(text) or not _count(image) or text + image != inputs:
        return None
    total = usage.get("total_tokens", inputs + outputs)
    if not _count(total) or total != inputs + outputs:
        return None
    # The raster image rate cannot price text from a separate SVG author.
    result = usage.get("output_tokens_details")
    if result is not None:
        if not isinstance(result, dict):
            return None
        written, rendered = result.get("text_tokens", 0), result.get("image_tokens")
        if not _count(written) or written or not _count(rendered) or rendered != outputs:
            return None

    # Cache reads are a subset of each input modality. A non-zero aggregate
    # alone suffices only if all input tokens belong to one modality.
    cached = usage.get("cached_tokens")
    split = usage.get("cached_tokens_details")
    if cached is not None and (not _count(cached) or cached > inputs):
        return None
    if split is None:
        if cached and text and image:
            return None
        from_text = cached if cached and text else 0
        from_image = cached if cached and image else 0
    elif isinstance(split, dict):
        from_text = split.get("cached_text_tokens")
        from_image = split.get("cached_image_tokens")
        if not _count(from_text) or not _count(from_image):
            return None
        if from_text > text or from_image > image:
            return None
        if cached is not None and from_text + from_image != cached:
            return None
    else:
        return None
    return text - from_text, from_text, image - from_image, from_image, outputs


def _image_cost(frame: dict, trace: Trace, catalog: Catalog, url: str) -> Decimal | None:
    """Price the provider's aggregate once, even for multiple output items or SSE copies."""
    output = frame.get("output")
    called = trace.image_call_seen
    first_id = None
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "image_generation_call":
                continue
            called = True
            if item.get("svg_usage") is not None or item.get("output_format") == "svg":
                trace.svg_output = True
            if first_id is None:
                first_id = item.get("id")
            elif item.get("id") != first_id:
                # The aggregate cannot prove coverage of each individual call.
                trace.multiple_image_calls = True
    tools = frame.get("tool_usage")
    usage = tools.get("image_gen") if isinstance(tools, dict) else None
    if usage is None and not called:
        return Decimal(0)
    if not isinstance(usage, dict) or (tokens := _image_tokens(usage)) is None:
        trace.image_usage_issue = "missing_or_invalid_usage"
        return None
    text, cached_text, image, cached_image, rendered = tokens
    if called and not rendered:
        trace.image_usage_issue = "missing_usage"
        return None
    if not any(tokens):
        return Decimal(0)
    if trace.svg_output:
        # The reference raster and SVG author have separate rates.
        trace.image_usage_issue = "unsupported_svg"
        return None
    prices = catalog.image_prices(url, trace.image_model) if trace.image_model else None
    if prices is None:
        trace.image_usage_issue = "unknown_rate"
        return None
    if (
        (text or image)
        and usage.get("cached_tokens") is None
        and usage.get("cached_tokens_details") is None
    ):
        trace.image_usage_issue = "cache_unknown"
    return (
        text * prices.text_input
        + cached_text * prices.cached_text_input
        + image * prices.image_input
        + cached_image * prices.cached_image_input
        + rendered * prices.image_output
    ) / MILLION


def _tool_cost(output: object, prices: dict[str, Decimal]) -> Decimal | None:
    """Count each completed, catalogued tool call once by type and provider ID."""
    total = Decimal(0)
    if not isinstance(output, list):
        return total
    seen: set[tuple[str, str]] = set()
    for item in output:
        if not isinstance(item, dict) or item.get("status") != "completed":
            continue
        kind, identifier = item.get("type"), item.get("id")
        if not isinstance(kind, str) or kind not in prices:
            continue
        if not isinstance(identifier, str) or not identifier:
            return None
        if (kind, identifier) in seen:
            continue
        seen.add((kind, identifier))
        total += prices[kind]
    return total


def _estimate(frame: dict, trace: Trace, catalog: Catalog) -> Decimal | None:
    """Include every attempt or omit the quote. The current call is logged after delivery."""
    config = trace.monitor.config
    model = config.models.get(trace.selected or "")
    if (
        model is None
        or model.service_tier not in (None, "default", "auto")
        or trace.nonstandard_pricing
        or frame.get("status") in ("queued", "in_progress")
    ):
        return None
    needs_confirmation = trace.auto_tier_seen or model.service_tier == "auto"
    if needs_confirmation and frame.get("service_tier") != "default":
        return None
    url = config.providers[model.provider].base_url
    rates = catalog.prices(url, model.model, "generation")
    tokens = _tokens(frame.get("usage"))
    if rates is None or tokens is None:
        return None
    total = rates.cost(tokens)
    if total is None:
        return None
    for attempt in trace.usage:
        name = attempt["configuration"]
        if name and config.models[name].service_tier not in (None, "default"):
            return None
        base = config.providers[attempt["provider"]].base_url
        rates = catalog.prices(base, attempt["model"], attempt["phase"])
        counts = attempt["tokens"]
        if rates is None or counts is None or (amount := rates.cost(counts)) is None:
            return None
        total += amount
    fixed = catalog.tool_prices(url)
    tools = _tool_cost(frame.get("output"), fixed)
    if tools is None:
        return None
    # Preserve a custom catalog's explicit per-call fee instead of billing it twice.
    if "image_generation_call" not in fixed:
        images = _image_cost(frame, trace, catalog, url)
        if images is None:
            return None
        total += images
    return total + tools


def set_response_cost(frame: dict, trace: Trace, catalog: Catalog) -> bool:
    """Replace any supplied price with the router's estimate. Return whether JSON changed."""
    metadata = frame.get("metadata")
    amount = _estimate(frame, trace, catalog)
    if amount is None:
        if isinstance(metadata, dict) and "cost_usd" in metadata:
            del metadata["cost_usd"]
            return True
        return False
    if not isinstance(metadata, dict):
        metadata = frame["metadata"] = {}
    # Emit a decimal string without exponents or insignificant fractional zeros.
    value = format(amount, "f")
    metadata["cost_usd"] = value.rstrip("0").rstrip(".") if "." in value else value
    return True

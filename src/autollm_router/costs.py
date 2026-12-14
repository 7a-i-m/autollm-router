# SPDX-FileCopyrightText: 2026 EPTM
# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Estimate the cost of a Responses request from the administrator's catalog."""

from decimal import Decimal

from .catalog import Catalog
from .monitoring import Trace, _tokens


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
        or model.service_tier not in (None, "default")
        or trace.nonstandard_pricing
        or frame.get("status") in ("queued", "in_progress")
    ):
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
    tools = _tool_cost(frame.get("output"), catalog.tool_prices(url))
    return total + tools if tools is not None else None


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

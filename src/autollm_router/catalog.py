# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Check candidate compatibility with each request.

Only the administrator's configuration supplies candidates. The catalog
describes what each destination can serve and its optional prices.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from itertools import chain
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, PositiveInt, field_validator, model_validator

from .config import Config, Name, Settings, normalize_url, read_settings

type Endpoint = Literal["chat/completions", "responses"]


# YAML numbers are ints or floats. Convert them to finite decimal rates at startup.
Price = Annotated[Decimal, Field(ge=0, strict=False, max_digits=28)]
MILLION = Decimal(1_000_000)


class Prices(Settings):
    """Describe standard and optional long-context USD rates per million tokens."""

    input: Price
    output: Price
    cached_input: Price | None = None
    cache_write: Price | None = None
    cache_write_12h: Price | None = None
    long_context_threshold: PositiveInt | None = None
    long_input: Price | None = None
    long_output: Price | None = None
    long_cached_input: Price | None = None
    long_cache_write: Price | None = None
    long_cache_write_12h: Price | None = None

    def cost(self, tokens: dict[str, int]) -> Decimal | None:
        """Price disjoint token counts, or return None when any used rate is unknown."""
        if any(type(count) is not int or count < 0 for count in tokens.values()):
            return None
        total_input = sum(count for kind, count in tokens.items() if kind != "output")
        long = self.long_context_threshold is not None and total_input > self.long_context_threshold
        total = Decimal(0)
        for kind, count in tokens.items():
            if count == 0:
                continue
            rate = getattr(self, f"long_{kind}" if long else kind, None)
            if not isinstance(rate, Decimal):
                return None
            total += rate * count
        return total / MILLION


class ImagePrices(Settings):
    """Describe image-model USD rates per million text and image tokens."""

    text_input: Price
    cached_text_input: Price
    image_input: Price
    cached_image_input: Price
    image_output: Price


class Capabilities(Settings):
    """Describe one model's supported requests, limits and rates at one destination."""

    endpoints: list[Endpoint] = Field(min_length=1)
    features: list[Name] = Field(default_factory=list)
    responses_features: list[Name] = Field(default_factory=list)
    efforts: list[Name] | None = None
    chat_function_efforts: list[Name] | None = None
    code_interpreter_efforts: list[Name] | None = None
    sampling_efforts: list[Name] | None = None
    context: PositiveInt | None = None
    max_input: PositiveInt | None = None
    max_output: PositiveInt | None = None
    generation: Prices | None = None
    decision: Prices | None = None

    @model_validator(mode="after")
    def validate_limits(self) -> Capabilities:
        """Check each declared token cap against the shared context window."""
        for limit in (self.max_input, self.max_output):
            if self.context and limit and limit > self.context:
                raise ValueError("A token limit exceeds the context window")
        return self


class Destination(Settings):
    """Group models, resource operations and fixed tool prices at one API base URL."""

    operations: list[Literal["files", "containers", "responses"]] = Field(default_factory=list)
    models: dict[Name, Capabilities]
    tool_prices: dict[Name, Price] = Field(default_factory=dict)
    image_prices: dict[Name, ImagePrices] = Field(default_factory=dict)


class Catalog(Settings):
    """Index provider metadata by URL so different hosts can reuse a model ID safely."""

    as_of: date | None = Field(default=None, strict=False)
    destinations: dict[str, Destination]

    @field_validator("destinations")
    @classmethod
    def normalize_destinations(cls, values: dict[str, Destination]) -> dict[str, Destination]:
        """Apply the same URL rules as the provider registry and reject key collisions."""
        normalized = {normalize_url(url): entry for url, entry in values.items()}
        if len(normalized) != len(values):
            raise ValueError("Duplicate destination after normalization")
        return normalized

    def lookup(self, base_url: str, model: str) -> Capabilities | None:
        """Find an exact model at a normalized base URL, or return None if unknown."""
        destination = self.destinations.get(base_url)
        return destination.models.get(model) if destination else None

    def supports(self, base_url: str, operation: str) -> bool:
        """Require an explicit declaration before forwarding a resource operation."""
        destination = self.destinations.get(base_url)
        return destination is not None and operation in destination.operations

    def prices(self, base_url: str, model: str, phase: str) -> Prices | None:
        """Return the model's configured decision or generation rates."""
        metadata = self.lookup(base_url, model)
        if metadata is None:
            return None
        if phase == "decision":
            return metadata.decision
        if phase == "generation":
            return metadata.generation
        return None

    def tool_prices(self, base_url: str) -> dict[str, Decimal]:
        """Return fixed per-call tool prices for one exact destination."""
        destination = self.destinations.get(base_url)
        return destination.tool_prices if destination else {}

    def image_prices(self, base_url: str, model: str) -> ImagePrices | None:
        """Return one image model's token rates at an exact destination."""
        destination = self.destinations.get(base_url)
        return destination.image_prices.get(model) if destination else None

    def exclusions(self, config: Config, endpoint: str, payload: dict) -> dict[str, str]:
        """Map each incompatible candidate name to its first technical exclusion reason.

        The router also checks who owns referenced resources before offering
        the remaining choices to the decision model.
        """
        required, estimated_input = _requirements(payload, endpoint)
        # Reserve the largest explicit output budget across both API dialects.
        output = max(
            (
                n
                for key in ("max_output_tokens", "max_completion_tokens", "max_tokens")
                if type(n := payload.get(key)) is int
            ),
            default=0,
        )
        include = payload.get("include")
        sampling = any(
            payload.get(key) is not None
            for key in ("temperature", "top_p", "logprobs", "top_logprobs")
        ) or (isinstance(include, list) and "message.output_text.logprobs" in include)
        excluded = {}
        for name, model in config.models.items():
            url = config.providers[model.provider].base_url
            # Unknown models can try ordinary text chat. Advanced features
            # need catalog evidence even when a candidate specifies an effort.
            cap = self.lookup(url, model.model) or _BASIC_CHAT
            effort = model.reasoning_effort
            missing = required.difference(cap.features)
            if endpoint == "responses":
                missing.difference_update(cap.responses_features)
            if endpoint not in cap.endpoints:
                excluded[name] = "unsupported endpoint"
            elif missing:
                # Includes provider-native tool names. Never log a client-supplied name.
                excluded[name] = "unsupported " + min(missing & _COMMON, default="tool")
            # A hosted interpreter also needs the container API and a
            # compatible effort on the selected generation model.
            elif "code_interpreter" in required and (
                endpoint != "responses"
                or not self.supports(url, "containers")
                or not _allowed(cap.code_interpreter_efforts, effort)
            ):
                excluded[name] = "unsupported code_interpreter"
            elif (
                endpoint == "chat/completions"
                and required.intersection(("function", "custom"))
                and not _allowed(cap.chat_function_efforts, effort)
            ):
                excluded[name] = "unsupported Chat function calling at configured effort"
            elif sampling and not _allowed(cap.sampling_efforts, effort):
                excluded[name] = "unsupported sampling parameter at configured effort"
            elif cap.max_output and output > cap.max_output:
                excluded[name] = "output limit"
            elif (cap.max_input and estimated_input > cap.max_input) or (
                cap.context and estimated_input + output > cap.context
            ):
                excluded[name] = "estimated context limit"
        return excluded


def load_catalog(path: Path | None = None) -> Catalog:
    """Load the bundled catalog or replace it entirely with the specified file."""
    return read_settings(path or Path(__file__).with_name("model_catalog.yaml"), Catalog)


_BASIC_CHAT = Capabilities(endpoints=["chat/completions"])
_COMMON = {"vision", "function", "files", "code_interpreter", "state", "structured", "summary"}


def _allowed(efforts: list[str] | None, effort: str | None) -> bool:
    """Check effort eligibility. A missing list allows all values and an empty list blocks all."""
    return efforts is None or effort in efforts


def _objects(value: object):
    """Yield object entries from an optional list of tools, messages or content parts."""
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                yield item


def _requirements(payload: dict, endpoint: str) -> tuple[set[str], int]:
    """Return required features and an input token estimate for the native endpoint.

    Budget one token per UTF-8 byte of visible text and tool definitions.
    The upstream tokenizer counts opaque files, prior server state and images.
    """
    required: set[str] = set()
    size = 0

    def text(value: object):
        """Count string bytes here and leave structured content for the part traversal."""
        nonlocal size
        if isinstance(value, str):
            size += len(value.encode("utf-8", errors="replace"))

    text(payload.get("instructions"))
    if payload.get("previous_response_id") or payload.get("conversation"):
        required.add("state")
    include = payload.get("include")
    if isinstance(include, list) and "reasoning.encrypted_content" in include:
        required.add("state")
    if payload.get("functions") or payload.get("function_call"):
        required.add("function")
    if endpoint == "chat/completions" and payload.get("web_search_options") is not None:
        required.add("web_search")
    needs_tool = bool(payload.get("parallel_tool_calls"))
    if payload.get("audio") is not None or payload.get("modalities") not in (None, ["text"]):
        required.add("non-text output")
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict) and (
        reasoning.get("summary") or reasoning.get("generate_summary")
    ):
        required.add("summary")
    # Count schemas as input, but never interpret their user-defined property
    # names as protocol fields that could change routing.
    for key in ("tools", "functions", "response_format", "text"):
        if key in payload:
            text(json.dumps(payload[key], ensure_ascii=False, separators=(",", ":")))
    settings = payload.get("text")
    for fmt in (
        payload.get("response_format"),
        settings.get("format") if isinstance(settings, dict) else None,
    ):
        if isinstance(fmt, dict) and fmt.get("type") in ("json_object", "json_schema"):
            required.add("structured")
    for tool in _objects(payload.get("tools")):
        kind = tool.get("type")
        required.add(kind if isinstance(kind, str) else "unknown tool")
    choice = payload.get("tool_choice")
    if (
        isinstance(choice, dict)
        and isinstance(choice.get("type"), str)
        and choice["type"] != "allowed_tools"
    ):
        required.add(choice["type"])

    items = payload.get("messages" if endpoint == "chat/completions" else "input")
    text(items)
    for message in _objects(items):
        kind = message.get("type")
        if endpoint == "chat/completions" and message.get("audio") is not None:
            required.add("unsupported modality")
        if kind in ("function_call", "function_call_output") or message.get("role") == "function":
            required.add("function")
        if kind in ("custom_tool_call", "custom_tool_call_output"):
            required.add("custom")
            text(message.get("input"))
        # Chat puts the arguments inside the tool call, unlike Responses.
        # A role=tool result can belong to either kind of Chat tool.
        if message.get("role") == "tool":
            needs_tool = True
        if isinstance(legacy := message.get("function_call"), dict):
            required.add("function")
            text(legacy.get("arguments"))
        for call in _objects(message.get("tool_calls")):
            tool = "custom" if call.get("type") == "custom" else "function"
            required.add(tool)
            if isinstance(details := call.get(tool), dict):
                text(details.get("input" if tool == "custom" else "arguments"))
        if kind in ("item_reference", "reasoning") or message.get("encrypted_content"):
            required.add("state")
        if kind == "code_interpreter_call":
            required.add("code_interpreter")
        if kind == "file_search_call":
            required.add("file_search")
            if isinstance(queries := message.get("queries"), list):
                for query in queries:
                    text(query)
            for result in _objects(message.get("results")):
                text(result.get("text"))
        for key in ("content", "arguments", "output", "text"):
            text(message.get(key))
        # A file or image can appear directly in Responses input, inside a
        # message, or in a tool result. Count the top-level text only once.
        for part in chain(
            [message], _objects(message.get("content")), _objects(message.get("output"))
        ):
            kind = part.get("type")
            if part is not message:
                text(part.get("text"))
            if kind in ("image_url", "input_image"):
                required.add("vision")
            elif kind in ("file", "input_file"):
                required.add("files")
            elif kind in ("input_audio", "input_video", "audio", "video"):
                required.add("unsupported modality")
    if needs_tool and "custom" not in required:
        required.add("function")
    return required, size

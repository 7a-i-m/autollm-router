# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Relay native provider responses while tracking resource ownership and usage.

JSON responses fit in a bounded buffer. Downloads and server-sent events (SSE)
flow chunk by chunk. Opt-in cost estimates require one bounded event at a time.
"""

import json
import re
from collections.abc import Callable, Iterator
from time import monotonic

import httpx
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.types import Send

from .affinity import Affinity
from .catalog import Catalog
from .costs import set_response_cost
from .monitoring import Trace
from .provider import Error, Provider, error_usage, read_limited
from .resources import observe_resource

_LINE_END = re.compile(rb"\r\n?|\n")
_DATA = re.compile(rb"(?:\A|[\r\n])data: ?([^\r\n]*)")


class Events:
    """Observe complete SSE events and optionally edit the JSON before forwarding."""

    def __init__(self, limit: int = 1 << 20):
        self.limit = limit
        # Keep only the original bytes while fragments arrive. The same buffer
        # serves both JSON decoding and byte-exact forwarding of unedited events.
        self.pending = bytearray()
        self.nonempty = False
        self.after_cr = False
        self.at_limit_cr = False
        self.skip = False
        self.done = False
        self.oversized_events = 0

    def feed(self, chunk: bytes) -> Iterator[dict]:
        """Observe events only. The caller forwards the original chunk immediately."""
        for _, event in self._frames(chunk):
            if event is not None:
                yield event

    def edit(self, chunk: bytes, update: Callable[[dict], bool]) -> bytes:
        """Emit completed events, preserving fields and framing around modified JSON."""
        parts = []
        for raw, event in self._frames(chunk):
            if event is not None and update(event):
                parts.append(_replace_data(raw, event))
            else:
                parts.append(raw)
        return b"".join(parts)

    def finish(self, update: Callable[[dict], bool], *, editing: bool) -> bytes:
        """Resolve a trailing CR at EOF and pass through any unterminated data once."""
        if editing:
            result = self.edit(b"", update) if self.at_limit_cr else b""
            if self.pending:
                result += self.pending
                self.pending.clear()
            return result
        if self.at_limit_cr:
            for event in self.feed(b""):
                update(event)
        self.pending.clear()
        return b""

    def _decode(self, raw: bytearray) -> dict | None:
        # SSE joins data fields with newlines and strips one optional space.
        data = b"\n".join(match[1] for match in _DATA.finditer(raw))
        if data == b"[DONE]":
            self.done = True
        elif data:
            try:
                event = json.loads(data)
            except (ValueError, RecursionError):
                return None
            if isinstance(event, dict):
                if event.get("type") == "response.completed":
                    self.done = True
                return event
        return None

    def _collect(self, piece: bytes, complete: bool) -> Iterator[tuple[bytearray, dict | None]]:
        """After an overflow, drain the event unchanged until the next blank line."""
        if not self.skip and len(self.pending) + len(piece) > self.limit:
            self.oversized_events += 1
            self.skip = True
        self.pending.extend(piece)
        if complete or self.skip:
            raw, self.pending = self.pending, bytearray()
            event = None if self.skip else self._decode(raw)
            if complete:
                self.skip = False
            yield raw, event

    def _frames(self, chunk: bytes) -> Iterator[tuple[bytearray, dict | None]]:
        """Count wire bytes, including all fields and CR, LF or CRLF delimiters."""
        start = pos = 0
        # A split CRLF belongs to the preceding line. For an already dispatched
        # event forward the LF immediately instead of prepending it to the next.
        if self.after_cr:
            pos = int(chunk.startswith(b"\n"))
            if self.at_limit_cr:
                yield from self._collect(chunk[:pos], True)
                start = pos
                self.at_limit_cr = False
            elif pos and not self.pending and not self.skip:
                yield bytearray(b"\n"), None
                start = pos
        self.after_cr = chunk.endswith(b"\r")
        for end in _LINE_END.finditer(chunk, pos):
            blank = not self.nonempty and pos == end.start()
            pos = end.end()
            self.nonempty = False
            if not blank:
                continue
            # At exactly the limit an optional final LF determines whether
            # to quote. Resolve that one ambiguous CR on the next chunk or EOF.
            if (
                self.after_cr
                and pos == len(chunk)
                and not self.skip
                and len(self.pending) + pos - start == self.limit
            ):
                self.at_limit_cr = True
                break
            yield from self._collect(chunk[start:pos], True)
            start = pos
        if start < len(chunk):
            self.nonempty = self.nonempty or pos < len(chunk)
            yield from self._collect(chunk[start:], False)


def _replace_data(raw: bytearray, event: dict) -> bytes:
    """Collapse multiline data into one field, retaining comments, IDs and event names."""
    try:
        encoded = json.dumps(
            event, allow_nan=False, ensure_ascii=False, separators=(",", ":")
        ).encode()
    except (ValueError, RecursionError):
        return bytes(raw)
    # Keep the last data line's terminator. Otherwise a CR from the first
    # line could merge with a final LF and erase the event boundary.
    lines = raw.splitlines(keepends=True)
    emitted = False
    for line in reversed(lines):
        if line.startswith(b"data:"):
            if emitted:
                line.clear()
            else:
                line[: len(line.rstrip(b"\r\n"))] = b"data: " + encoded
                emitted = True
    return b"".join(lines)


def headers(response: httpx.Response) -> dict[str, str]:
    """Keep useful end-to-end headers for the decoded response body."""
    # HTTPX may decompress the body. Starlette handles framing and length.
    allowed = {
        "content-type",
        "content-disposition",
        "content-range",
        "accept-ranges",
        "cache-control",
        "retry-after",
        "x-request-id",
        "openai-processing-ms",
        "etag",
        "last-modified",
        "expires",
    }
    # Starlette encodes header values as Latin-1. Decode with the same codec
    # to preserve the original bytes, including UTF-8 download filenames.
    raw = httpx.Headers(response.headers.raw, encoding="latin-1")
    connection = {v.strip().lower() for v in raw.get("connection", "").split(",")}
    return {
        k: v
        for k, v in raw.items()
        if (k in allowed or k.startswith("x-ratelimit-")) and k not in connection
    }


def has_output(event: dict) -> bool:
    """Recognize the first output delta for the time-to-first-token measurement."""
    # Responses names each delta event. Chat Completions nests deltas under choices.
    kind = event.get("type")
    if isinstance(kind, str) and kind.endswith(".delta") and event.get("delta"):
        return True
    choices = event.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            delta = choice.get("delta") if isinstance(choice, dict) else None
            if isinstance(delta, dict) and any(
                delta.get(k)
                for k in ("content", "reasoning_content", "refusal", "tool_calls", "function_call")
            ):
                return True
    return False


async def relay(
    request: Request,
    response: httpx.Response,
    provider: Provider,
    affinity: Affinity,
    trace: Trace,
    send: Send,
    catalog: Catalog,
) -> None:
    """Send the upstream result in its native format and account for this attempt."""
    status = response.status_code
    if response.is_redirect:
        raise Error("Provider redirect refused", 502)
    outgoing = headers(response)
    # A downloaded file can itself contain SSE or JSON. Treat its bytes as opaque.
    binary = request.scope["route"].path.endswith("/content")
    events = (
        Events(provider.config.max_sse_event_mib << 20)
        if "text/event-stream" in outgoing.get("content-type", "").lower() and not binary
        else None
    )
    price = trace.endpoint == "responses" and provider.config.response_costs
    if price and response.is_success:
        # An upstream validator cannot describe an edited representation.
        outgoing.pop("etag", None)
    generation = trace.endpoint in ("chat/completions", "responses")
    stored_response = trace.endpoint == "response_resource" and request.method != "DELETE"

    def observe(data: dict) -> None:
        """Learn resource IDs and detect failures even inside an HTTP 200 stream."""
        if generation:
            assert trace.provider
            affinity.observe(data, trace.provider, trace)
        else:
            observe_resource(request, data, affinity, trace)
        if generation or stored_response:
            frame = data.get("response", data)
            if data.get("type") in ("error", "response.failed") or data.get("error"):
                trace.failed = True
            if isinstance(frame, dict):
                if frame.get("status") in ("failed", "incomplete"):
                    trace.failed = True
                trace.observe_usage(frame)

    def observe_event(event: dict) -> bool:
        """Track the original event before editing a terminal Responses snapshot."""
        if generation and trace.ttft is None and has_output(event):
            trace.ttft = monotonic() - trace.started
        observe(event)
        if price and event.get("type") in (
            "response.completed",
            "response.incomplete",
            "response.failed",
        ):
            frame = event.get("response")
            if isinstance(frame, dict):
                return set_response_cost(frame, trace, catalog)
        return False

    async def chunks():
        """Observe each chunk before delivery so cited files are immediately usable."""
        async for chunk in response.aiter_bytes():
            if events and price:
                chunk = events.edit(chunk, observe_event)
            elif events:
                for event in events.feed(chunk):
                    observe_event(event)
            if events:
                # Trace logs only the count. Never expose the skipped event contents.
                trace.oversized_events = events.oversized_events
            # Starlette awaits the client write before requesting the next chunk.
            if chunk:
                yield chunk
        if events and (tail := events.finish(observe_event, editing=price)):
            yield tail
        # Clean HTTP EOF can still truncate a model's answer. Record the error
        # without fabricating a final event or retrying the request.
        if events and (generation or stored_response) and not events.done:
            trace.failed = True

    if response.is_success and (binary or events):
        if events:
            outgoing["x-accel-buffering"] = "no"
        await StreamingResponse(chunks(), status, outgoing).stream_response(send)
        return

    data = await read_limited(response)
    if not response.is_success:
        if generation:
            trace.reported_usage = error_usage(data)
        data = provider.redact_error(data)
    else:
        try:
            parsed = json.loads(data) if data else {}
        except (ValueError, RecursionError):
            raise Error("Expected a JSON provider response", 502) from None
        if isinstance(parsed, dict):
            observe(parsed)
            if price and set_response_cost(parsed, trace, catalog):
                try:
                    data = json.dumps(
                        parsed, allow_nan=False, ensure_ascii=False, separators=(",", ":")
                    ).encode()
                except (ValueError, RecursionError):
                    raise Error("Invalid provider response", 502) from None
    await Response(data, status, outgoing)(request.scope, request.receive, send)

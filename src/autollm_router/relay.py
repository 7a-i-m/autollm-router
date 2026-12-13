# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Relay native provider responses while tracking resource ownership and usage.

JSON responses fit in a bounded buffer. Downloads and server-sent events (SSE)
flow chunk by chunk, with a separate parser observing copies of SSE data.
"""

import json
import re
from collections.abc import Iterator
from time import monotonic

import httpx
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.types import Send

from .affinity import Affinity
from .monitoring import Trace
from .provider import Error, Provider, error_usage, read_limited
from .resources import observe_resource


class Events:
    """Incremental SSE observer supporting CR, LF and CRLF split at any byte."""

    def __init__(self, limit: int = 1 << 20):
        """Allocate one stream's parser state and cap the bytes kept for each event."""
        self.limit = limit
        # A transport chunk can split a UTF-8 character, a line or a whole event.
        # Keep the unfinished line separate from the event's completed data lines.
        self.line = bytearray()
        self.data = bytearray()
        self.after_cr = False
        self.skip = False
        self.nonempty = False
        self.done = False

    def feed(self, chunk: bytes) -> Iterator[dict]:
        """Yield complete JSON objects and carry partial SSE data into the next call."""
        start = 0
        for end in re.finditer(rb"[\r\n]", chunk):
            piece = chunk[start : end.start()]
            start = end.end()
            # A CR already ended the line. Count the following LF as part of that
            # same terminator even when the two bytes arrive in separate chunks.
            skip_lf = not piece and self.after_cr and end.group() == b"\n"
            self.after_cr = end.group() == b"\r"
            if skip_lf:
                continue
            self.append(piece)
            if not self.nonempty:
                # A blank line ends the event. Only now is the payload ready to parse.
                if not self.skip and self.data == b"[DONE]\n":
                    self.done = True
                elif self.data and not self.skip:
                    try:
                        event = json.loads(self.data)
                        if isinstance(event, dict):
                            if event.get("type") == "response.completed":
                                self.done = True
                            yield event
                    except (ValueError, RecursionError):
                        pass  # Malformed events are still relayed byte for byte.
                self.data.clear()
                self.skip = False
            elif not self.skip and self.line.startswith(b"data:"):
                # SSE joins data fields with newlines and strips one optional space.
                self.data.extend(self.line[5:].removeprefix(b" ") + b"\n")
            self.line.clear()
            self.nonempty = False
        if start < len(chunk):
            self.after_cr = False
            self.append(chunk[start:])

    def append(self, piece: bytes) -> None:
        """Buffer part of a line, skipping the rest of the event if it exceeds the limit."""
        if piece:
            # Even a discarded line with content must count as nonempty.
            self.nonempty = True
            if len(self.data) + len(self.line) + len(piece) > self.limit:
                self.skip = True
            elif not self.skip:
                self.line.extend(piece)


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
) -> None:
    """Send the upstream result in its native format and account for this attempt."""
    status = response.status_code
    if response.is_redirect:
        raise Error("Provider redirect refused", 502)
    outgoing = headers(response)
    # A downloaded file can itself contain SSE or JSON. Treat its bytes as opaque.
    binary = request.scope["route"].path.endswith("/content")
    events = (
        Events()
        if "text/event-stream" in outgoing.get("content-type", "").lower() and not binary
        else None
    )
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

    async def chunks():
        """Observe each chunk before delivery so cited files are immediately usable."""
        async for chunk in response.aiter_bytes():
            if events:
                for event in events.feed(chunk):
                    if generation and trace.ttft is None and has_output(event):
                        trace.ttft = monotonic() - trace.started
                    observe(event)
            # Starlette awaits the client write before requesting the next chunk.
            yield chunk
        # Clean HTTP EOF can still truncate a model's answer. Record the error
        # without fabricating a final event or retrying the request.
        if events and (generation or stored_response) and not events.done:
            trace.failed = True

    try:
        if response.is_success and (binary or events):
            if events:
                outgoing["x-accel-buffering"] = "no"
            await StreamingResponse(chunks(), status, outgoing).stream_response(send)
        else:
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
            await Response(data, status, outgoing)(request.scope, request.receive, send)
    finally:
        if generation or stored_response:
            trace.finish_usage()

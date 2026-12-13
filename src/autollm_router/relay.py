# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Pass bytes through. Observe bounded, complete JSON events on the side."""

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
        self.limit = limit
        self.line = bytearray()
        self.data = bytearray()
        self.after_cr = False
        self.skip = False
        self.nonempty = False

    def feed(self, chunk: bytes) -> Iterator[dict]:
        start = 0
        for end in re.finditer(rb"[\r\n]", chunk):
            piece = chunk[start : end.start()]
            start = end.end()
            skip_lf = not piece and self.after_cr and end.group() == b"\n"
            self.after_cr = end.group() == b"\r"
            if skip_lf:
                continue
            self.append(piece)
            if not self.nonempty:
                if self.data and not self.skip:
                    try:
                        event = json.loads(self.data)
                        if isinstance(event, dict):
                            yield event
                    except (ValueError, RecursionError):
                        pass  # Includes [DONE]. The original bytes are always relayed.
                self.data.clear()
                self.skip = False
            elif not self.skip and self.line.startswith(b"data:"):
                self.data.extend(self.line[5:].removeprefix(b" ") + b"\n")
            self.line.clear()
            self.nonempty = False
        if start < len(chunk):
            self.after_cr = False
            self.append(chunk[start:])

    def append(self, piece: bytes) -> None:
        if piece:
            self.nonempty = True
            if len(self.data) + len(self.line) + len(piece) > self.limit:
                self.skip = True
            elif not self.skip:
                self.line.extend(piece)


def headers(response: httpx.Response) -> dict[str, str]:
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
    connection = {v.strip().lower() for v in response.headers.get("connection", "").split(",")}
    return {
        k: v
        for k, v in response.headers.items()
        if (k in allowed or k.startswith("x-ratelimit-")) and k not in connection
    }


def has_output(event: dict) -> bool:
    """Skip SSE comments, metadata and role-only deltas when measuring TTFT."""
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
    status = response.status_code
    if response.is_redirect:
        raise Error("Provider redirect refused", 502)
    outgoing = headers(response)
    binary = request.scope["route"].path.endswith("/content")
    events = (
        Events()
        if "text/event-stream" in outgoing.get("content-type", "").lower() and not binary
        else None
    )
    generation = trace.endpoint in ("chat/completions", "responses")
    usage = None

    def observe(data: dict) -> None:
        nonlocal usage
        if generation:
            assert trace.provider
            affinity.observe(data, trace.provider, trace)
            frame = data.get("response", data)
            if data.get("type") in ("error", "response.failed") or data.get("error"):
                trace.failed = True
            if isinstance(frame, dict) and frame.get("status") == "failed":
                trace.failed = True
            if isinstance(frame, dict) and frame.get("usage") is not None:
                usage = frame["usage"]
        else:
            observe_resource(request, data, affinity, trace)

    async def chunks():
        async for chunk in response.aiter_bytes():
            if events:
                for event in events.feed(chunk):
                    if generation and trace.ttft is None and has_output(event):
                        trace.ttft = monotonic() - trace.started
                    observe(event)
            yield chunk

    try:
        if response.is_success and (binary or events):
            if events:
                outgoing["x-accel-buffering"] = "no"
            await StreamingResponse(chunks(), status, outgoing).stream_response(send)
        else:
            data = await read_limited(response)
            if not response.is_success:
                usage = error_usage(data)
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
        if generation:
            trace.record_usage("generation", usage)

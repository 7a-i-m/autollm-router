# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Send requests to configured providers and enforce body size limits.

The HTTP clients reuse connections across accounts. Each outgoing request
gets fresh headers and only the credentials for its selected destination.
"""

import json
import os
from collections.abc import AsyncIterator
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import Config

MAX_UPLOAD = 512 << 20
MAX_RESPONSE = 16 << 20


class Error(Exception):
    """A local failure whose message is safe to return to the client."""

    def __init__(self, message: str, status: int = 400, param: str | None = None):
        """Attach the HTTP status and, when known, the offending request field."""
        self.status = status
        self.param = param
        self.message = message

    def response(self) -> JSONResponse:
        """Build an OpenAI-compatible error and suggest a retry delay on saturation."""
        category = {401: "authentication", 429: "rate_limit"}.get(
            self.status, "server" if self.status >= 500 else "invalid_request"
        )
        return JSONResponse(
            {
                "error": {
                    "message": self.message,
                    "type": category + "_error",
                    "param": self.param,
                    "code": None,
                }
            },
            self.status,
            headers={"Retry-After": "1"} if self.status == 429 else None,
        )


async def upload(request: Request, limit: int = MAX_UPLOAD) -> AsyncIterator[bytes]:
    """Yield the client body as it arrives, preserving multipart boundaries."""
    total = 0
    length = request.headers.get("content-length")
    if length and (not length.isdecimal() or len(length) > 12 or int(length) > limit):
        raise Error("Request body too large", 413)
    # A chunked upload can omit Content-Length. Enforce the actual size in all cases.
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise Error("Request body too large", 413)
        yield chunk


def _encode(payload: dict) -> bytes:
    """Use the same strict JSON encoding for input validation and upstream requests."""
    return json.dumps(payload, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()


async def _once(data: bytes) -> AsyncIterator[bytes]:
    """Release the encoded body once sent, even if the transport retains the stream."""
    yield data


async def read_json(request: Request, limit: int) -> dict[str, Any]:
    """Read a bounded JSON object while preserving provider-specific fields."""
    buf = bytearray()
    async for chunk in upload(request, limit):
        buf.extend(chunk)
    try:
        value = json.loads(buf)
        if isinstance(value, dict):
            # Reject non-finite floats, invalid surrogates and excessively deep trees.
            _encode(value)
            return value
    except (ValueError, RecursionError):
        pass
    raise Error("Expected a valid JSON object")


async def read_limited(response: httpx.Response, limit: int = MAX_RESPONSE) -> bytes:
    """Buffer a provider reply for parsing, applying the byte limit after decompression."""
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > limit:
            raise Error("Provider JSON exceeds the response limit", 502)
        body.extend(chunk)
    return bytes(body)


def error_usage(body: bytes) -> object:
    """A refused or failed attempt can still report billable tokens."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return data.get("usage") if isinstance(data, dict) else None


class NoCookies(DefaultCookiePolicy):
    """Keep provider session state out of the shared HTTP client's cookie jar."""

    def set_ok(self, *args: Any, **kwargs: Any) -> bool:
        """Reject every cookie offered by a provider."""
        return False


def pool(transport: httpx.AsyncBaseTransport | None, keepalive: int) -> httpx.AsyncClient:
    """Create a reusable HTTP client with a per-pool idle connection budget."""
    return httpx.AsyncClient(
        # Retire idle connections before Uvicorn's default five-second close.
        limits=httpx.Limits(
            max_connections=100, max_keepalive_connections=keepalive, keepalive_expiry=4
        ),
        cookies=CookieJar(policy=NoCookies()),
        # HTTPX times out individual network operations, allowing longer active
        # streams. The decision client applies its own shorter overall deadline.
        timeout=300,
        transport=transport,
        # Redirects and environment proxies could change where a request is sent.
        follow_redirects=False,
        trust_env=False,
    )


class Provider:
    """Dispatch Decisions, generation and resource requests through one provider registry."""

    def __init__(self, config: Config, client: httpx.AsyncClient, decisions: httpx.AsyncClient):
        """Resolve provider secrets once and include the service key in error redaction."""
        self.client = client
        self.decisions = decisions
        self.config = config
        self.keys = {
            name: os.environ[p.api_key_env] for name, p in config.providers.items() if p.api_key_env
        }
        self.secrets = (*self.keys.values(), os.environ["AUTOLLM_API_KEY"])

    async def send(
        self,
        provider: str,
        path: str,
        *,
        method: str = "POST",
        payload: dict | None = None,
        body: AsyncIterator[bytes] | None = None,
        content_type: str | None = None,
        idempotency_key: str | None = None,
        query: bytes = b"",
    ) -> httpx.Response:
        """Send JSON or a streamed upload to a relative API path.

        The caller owns the open response and must close it even on cancellation.
        """
        headers = {"accept-encoding": "identity"}
        if key := self.keys.get(provider):
            headers["authorization"] = f"Bearer {key}"
        if idempotency_key:
            headers["idempotency-key"] = idempotency_key
        if content_type:
            headers["content-type"] = content_type
        # The configured base already includes the provider's API prefix, such as /v1.
        base = self.config.providers[provider].base_url.rstrip("/")
        url = httpx.URL(f"{base}/{path}").copy_with(query=query or None)
        if payload is not None:
            data = _encode(payload)
            headers["content-type"] = "application/json"
            headers["content-length"] = str(len(data))
            body = _once(data)
            del data
        request = httpx.Request(method, url, headers=headers, content=body)
        client = self.decisions if path == "decisions" else self.client
        response = await client.send(request, stream=True)
        # Some transports cache the consumed body on the request. Only its
        # method and URL are needed for HTTPX errors during response streaming.
        response.request = httpx.Request(method, url)
        return response

    def redact_error(self, body: bytes) -> bytes:
        """Mask any configured keys echoed verbatim in an upstream error body."""
        for key in self.secrets:
            body = body.replace(key.encode(), b"[redacted]")
        return body

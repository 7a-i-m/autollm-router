# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Pooled HTTP transport. Requests never inherit client credentials or cookies."""

import json
import os
from collections.abc import AsyncIterator
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import Config

MAX_JSON = 8 << 20
MAX_UPLOAD = 512 << 20
MAX_RESPONSE = 16 << 20


class Error(Exception):
    def __init__(self, message: str, status: int = 400, param: str | None = None):
        self.status = status
        self.param = param
        self.message = message

    def response(self) -> JSONResponse:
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
    total = 0
    length = request.headers.get("content-length")
    if length and (not length.isdecimal() or len(length) > 12 or int(length) > limit):
        raise Error("Request body too large", 413)
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise Error("Request body too large", 413)
        yield chunk


async def read_json(request: Request) -> dict[str, Any]:
    buf = bytearray()
    async for chunk in upload(request, MAX_JSON):
        buf.extend(chunk)
    try:
        value = json.loads(buf)
        if isinstance(value, dict):
            # Reject non-finite floats, invalid surrogates and excessively deep trees.
            json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
            return value
    except (ValueError, RecursionError):
        pass
    raise Error("Expected a valid JSON object")


async def read_limited(response: httpx.Response, limit: int = MAX_RESPONSE) -> bytes:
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
    def set_ok(self, *args: Any, **kwargs: Any) -> bool:
        return False


def pool(transport: httpx.AsyncBaseTransport | None, keepalive: int) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        # Retire idle connections before Uvicorn's default five-second close.
        limits=httpx.Limits(
            max_connections=100, max_keepalive_connections=keepalive, keepalive_expiry=4
        ),
        cookies=CookieJar(policy=NoCookies()),
        timeout=300,
        transport=transport,
        follow_redirects=False,
        trust_env=False,
    )


class Provider:
    def __init__(self, config: Config, client: httpx.AsyncClient, decisions: httpx.AsyncClient):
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
        query: bytes = b"",
    ) -> httpx.Response:
        headers = {"accept-encoding": "identity"}
        if key := self.keys.get(provider):
            headers["authorization"] = f"Bearer {key}"
        if content_type:
            headers["content-type"] = content_type
        base = self.config.providers[provider].base_url.rstrip("/")
        url = httpx.URL(f"{base}/{path}").copy_with(query=query or None)
        request = httpx.Request(method, url, headers=headers, json=payload, content=body)
        client = self.decisions if path == "decisions" else self.client
        return await client.send(request, stream=True)

    def redact_error(self, body: bytes) -> bytes:
        for key in self.secrets:
            body = body.replace(key.encode(), b"[redacted]")
        return body

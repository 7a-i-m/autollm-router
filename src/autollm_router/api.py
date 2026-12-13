# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Expose the virtual model, generation endpoints and approved resource operations.

FastAPI matches each route and checks credentials. ProxyResponse then owns the
ASGI exchange so admission and disconnect handling cover the entire stream.
"""

import asyncio
import hmac
import os
from contextlib import asynccontextmanager
from time import monotonic

import httpx
from fastapi import FastAPI, Request
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.types import Message, Receive, Scope, Send

from .affinity import Affinity
from .catalog import Catalog
from .config import Config
from .monitoring import Monitor, Trace
from .provider import Error, Provider, pool, read_json
from .relay import relay
from .resources import ROUTES, resource
from .routing import generate, route

WAIT_TIMEOUT = 10.0


class Service:
    """Share provider connections, resource ownership and capacity across one app."""

    def __init__(self, config: Config, catalog: Catalog):
        """Set up process-local state. The app lifespan supplies the HTTP clients."""
        self.config = config
        self.catalog = catalog
        self.monitor = Monitor(config, catalog)
        self.affinity = Affinity()
        self.token = os.environ["AUTOLLM_API_KEY"].encode()
        self.slots = asyncio.Semaphore(100)
        self.waiting = 0
        self.provider: Provider

    def authorized(self, request: Request) -> bool:
        """Compare the client's bearer token against the router's own service key."""
        scheme, _, key = request.headers.get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(key.encode(), self.token)

    @asynccontextmanager
    async def admit(self, trace: Trace):
        """Bound the wait for capacity and hold one slot until dispatch exits."""
        # The semaphore caps active requests. A separate count bounds its waiters.
        if self.slots.locked() and self.waiting >= 100:
            raise Error("Queue full", 429)
        self.waiting += 1
        self.monitor.waiting(1)
        try:
            async with asyncio.timeout(WAIT_TIMEOUT):
                await self.slots.acquire()
        except TimeoutError:
            raise Error("Queue timeout", 429) from None
        finally:
            # Cancellation while queued must also free a place in the waiting line.
            self.waiting -= 1
            self.monitor.waiting(-1)
            trace.wait = monotonic() - trace.started
        self.monitor.active(1)
        try:
            yield
        finally:
            self.slots.release()
            self.monitor.active(-1)

    async def dispatch(self, request: Request, trace: Trace, send: Send) -> None:
        """Answer locally, route a generation, or contact the owner of a resource."""
        endpoint = trace.endpoint
        if endpoint == "models":
            result = {
                "object": "list",
                "data": [
                    {
                        "id": self.config.model_name,
                        "object": "model",
                        "owned_by": "autollm",
                        "created": 0,
                    }
                ],
            }
            await JSONResponse(result)(request.scope, request.receive, send)
            return
        generation = endpoint in ("route", "responses", "chat/completions")
        if generation:
            payload = await read_json(request)
            # The diagnostic route accepts either native body and stops after selection.
            target = (
                ("chat/completions" if "messages" in payload else "responses")
                if endpoint == "route"
                else endpoint
            )
            eligible = await route(
                self.provider, self.catalog, self.affinity, payload, target, trace
            )
            if endpoint == "route":
                diagnostic = {
                    "configuration": trace.selected,
                    "eligible": eligible,
                    "confidence": trace.confidence,
                    "fallbacks": trace.fallbacks,
                }
                await JSONResponse(diagnostic)(request.scope, request.receive, send)
                return
        started = monotonic()
        try:
            if generation:
                response = await generate(self.provider, endpoint, payload, eligible, trace)
            else:
                response = await resource(
                    request, self.provider, self.catalog, self.affinity, trace
                )
            try:
                await relay(request, response, self.provider, self.affinity, trace, send)
            finally:
                await response.aclose()
        finally:
            trace.upstream = monotonic() - started
            # A transport failure can happen before relay sees any response.
            # Record missing usage only if the final attempt has no entry yet.
            if (
                generation
                and trace.selected
                and not any(
                    item["phase"] == "generation" and item["configuration"] == trace.selected
                    for item in trace.usage
                )
            ):
                trace.record_usage("generation", None)


class ProxyResponse(Response):
    """Watch disconnects even while waiting for Decisions or upstream headers."""

    def __init__(self, service: Service):
        """Defer upstream work until FastAPI hands us the ASGI receive and send channels."""
        super().__init__()
        self.service = service

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run one exchange and finish its trace on success, failure or cancellation."""
        # Body chunks and disconnects arrive on the same channel. A single reader
        # separates them, with room for one queued chunk to limit upload read-ahead.
        queue: asyncio.Queue[Message] = asyncio.Queue(1)
        request = Request(scope, queue.get)
        trace = Trace(self.service.monitor, scope["route"].name)
        status = 0
        completed = cancelled = False

        async def forward(message: Message):
            """Track when headers commit the HTTP status and when the body ends."""
            nonlocal status, completed
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                completed = True
            await send(message)

        async def listen():
            """Feed Starlette the request body and exit when the client disconnects."""
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                await queue.put(message)

        async def process():
            """Keep the slot through the last client write and upstream cleanup."""
            async with self.service.admit(trace):
                await self.service.dispatch(request, trace, forward)

        async def run():
            """Race dispatch against disconnection, then await both tasks' cleanup."""
            nonlocal cancelled
            reader = asyncio.create_task(listen())
            work = asyncio.create_task(process())
            try:
                await asyncio.wait((reader, work), return_when=asyncio.FIRST_COMPLETED)
                # Some servers report disconnect as soon as the final body is sent.
                # Let a completed exchange finish its accounting in that case.
                if reader.done() and not completed and not work.done():
                    cancelled = True
                    return
                await work
            finally:
                reader.cancel()
                work.cancel()
                await asyncio.gather(reader, work, return_exceptions=True)

        try:
            failure = None
            try:
                await run()
            except Error as exc:
                failure = exc
            except httpx.TimeoutException:
                failure = Error("Provider timeout", 504)
            except httpx.HTTPError:
                failure = Error("Provider transport error", 502)
            except OSError:
                cancelled = True
            if failure:
                if not status:
                    await failure.response()(scope, receive, forward)
                else:
                    # No second status or fabricated completion after streaming begins.
                    status = failure.status
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            # A disconnect before headers has no HTTP status. Use 499 in the trace.
            trace.finish(status or (499 if cancelled else 500), cancelled)


def create_app(
    config: Config, catalog: Catalog, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    """Build an independent router instance, optionally using a test HTTP transport."""
    service = Service(config, catalog)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Open the shared connection pools at startup and close both at shutdown."""
        # Long-lived streams must not compete with the two-second routing deadline.
        async with pool(transport, 80) as client, pool(transport, 20) as decisions:
            service.provider = Provider(config, client, decisions)
            yield

    app = FastAPI(lifespan=lifespan, openapi_url=None, redirect_slashes=False)
    app.state.monitor = service.monitor

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        """Give unsupported routes and methods the same error shape as the proxy."""
        return Error("Unsupported endpoint or method", exc.status_code).response()

    @app.get("/health")
    @app.get("/ready")
    async def health():
        """Report local startup success without spending provider quota."""
        return {"status": "ok"}

    if config.prometheus:

        @app.get("/metrics")
        async def metrics(request: Request):
            """Serve this app's Prometheus registry to authenticated scrapers."""
            if not service.authorized(request):
                return Error("Invalid service key", 401).response()
            assert service.monitor.registry is not None
            return Response(
                generate_latest(service.monitor.registry), media_type=CONTENT_TYPE_LATEST
            )

    async def handle(request: Request) -> Response:
        """Reject unauthorized callers before reading the body or taking a slot."""
        if not service.authorized(request):
            return Error("Invalid service key", 401).response()
        return ProxyResponse(service)

    # Route names drive dispatch and keep resource IDs out of metric labels.
    for endpoint in ["models", "chat/completions", "responses", "route"]:
        app.add_api_route(
            "/v1/" + endpoint,
            handle,
            methods=["GET" if endpoint == "models" else "POST"],
            name=endpoint,
        )
    for path, methods in ROUTES.items():
        operation = path.split("/")[0]
        app.add_api_route(
            "/v1/" + path,
            handle,
            methods=methods,
            name="response_resource" if operation == "responses" else operation,
        )
    return app

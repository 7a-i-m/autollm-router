# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Exercise admission and disconnects while upstream requests are still open."""

import asyncio
import json
import re

import httpx
import pytest
from conftest import SINGLE, choice
from fastapi import FastAPI
from starlette.types import Message

from autollm_router import api

BODY = {"model": "auto", "input": "hello"}


def _app(client: httpx.AsyncClient) -> FastAPI:
    # HTTPX buffers ASGI responses. Use the same app directly to inject a disconnect.
    transport = client._transport
    assert isinstance(transport, httpx.ASGITransport)
    assert isinstance(transport.app, FastAPI)
    return transport.app


def _slots(client: httpx.AsyncClient) -> tuple[float, float]:
    sample = _app(client).state.monitor.registry.get_sample_value
    return sample("autollm_active_requests"), sample("autollm_waiting_requests")


def _scope(request: httpx.Request) -> dict:
    return {
        "type": "http",
        "http_version": "1.1",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "scheme": "http",
        "method": request.method,
        "path": request.url.path,
        "query_string": b"",
        "headers": [(name.lower(), value) for name, value in request.headers.raw],
    }


@pytest.mark.parametrize("expire", [False, True], ids=["queue-full", "wait-timeout"])
async def test_admission_and_recovery(service, monkeypatch, expire):
    unblock = asyncio.Event()
    saturated = asyncio.Event()
    queued_requests = 1 if expire else 100
    queue_ready = asyncio.Event()
    entered = 0

    async def handle(request):
        nonlocal entered
        assert request.url.path == "/v1/responses"
        entered += 1
        if entered == 100:
            saturated.set()
        await unblock.wait()
        return httpx.Response(200, json={"output": []})

    if expire:
        monkeypatch.setattr(api, "WAIT_TIMEOUT", 0.1)
    async with service(handle, **SINGLE) as client:
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            active = [
                group.create_task(client.post("/v1/responses", json=BODY)) for _ in range(100)
            ]
            await saturated.wait()
            assert _slots(client) == (100, 0)
            monitor = _app(client).state.monitor
            waiting = monitor.waiting

            def track_queue(delta):
                waiting(delta)
                if _slots(client) == (100, queued_requests):
                    queue_ready.set()

            monkeypatch.setattr(monitor, "waiting", track_queue)
            queued = [
                group.create_task(client.post("/v1/responses", json=BODY))
                for _ in range(queued_requests)
            ]
            await queue_ready.wait()
            if expire:
                rejected = await queued.pop()
                assert _slots(client) == (100, 0)
            else:
                # The 201st request cannot join the queue even briefly.
                async with asyncio.timeout(2):
                    rejected = await client.post("/v1/responses", json=BODY)
                assert _slots(client) == (100, 100)
            assert rejected.status_code == 429
            assert rejected.json()["error"]["type"] == "rate_limit_error"
            assert int(rejected.headers["retry-after"]) > 0
            assert entered == 100
            unblock.set()
        assert all(task.result().status_code == 200 for task in active + queued)
        assert entered == 100 + len(queued)
        assert _slots(client) == (0, 0)
        assert (await client.post("/v1/responses", json=BODY)).is_success


@pytest.mark.parametrize("receive_error", [False, True], ids=["disconnect", "read-error"])
async def test_queued_disconnect_never_starts_generation(service, receive_error):
    saturated = asyncio.Event()
    release = asyncio.Event()
    last_chunk = asyncio.Event()
    calls = 0

    async def handle(request):
        nonlocal calls
        calls += 1
        if calls == 100:
            saturated.set()
        await release.wait()
        return httpx.Response(200, json={"output": []})

    async with service(handle, **SINGLE) as client:
        request = client.build_request("POST", "/v1/responses", json=BODY)
        chunks = iter([(request.content[:12], True), (request.content[12:], False)])

        async def receive():
            if last_chunk.is_set():
                if receive_error:
                    raise ConnectionResetError
                return {"type": "http.disconnect"}
            chunk, more = next(chunks)
            if not more:
                last_chunk.set()
            return {"type": "http.request", "body": chunk, "more_body": more}

        async def send(message):
            pytest.fail("Sent a reply to a disconnected client")

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            for _ in range(100):
                group.create_task(client.post("/v1/responses", json=BODY))
            await saturated.wait()
            group.create_task(_app(client)(_scope(request), receive, send))
            # The listener has read both chunks but its queue holds only one.
            await last_chunk.wait()
            release.set()
        assert calls == 100
        assert _slots(client) == (0, 0)


class PausedStream(httpx.AsyncByteStream):
    """Pause upstream after a fragmented prefix until the test releases the tail."""

    def __init__(
        self,
        first: bytes,
        last: bytes,
        release: asyncio.Event,
        barrier: asyncio.Barrier | None = None,
    ):
        self.first = first
        self.last = last
        self.release = release
        self.barrier = barrier
        self.closed = False

    async def __aiter__(self):
        for offset in range(0, len(self.first), 17):
            yield self.first[offset : offset + 17]
        if self.barrier is not None:
            await self.barrier.wait()
        await self.release.wait()
        yield self.last

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize("before_headers", [True, False], ids=["before-headers", "mid-sse"])
async def test_disconnect_cancels_upstream(service, before_headers):
    messages: asyncio.Queue[Message] = asyncio.Queue()
    hang = asyncio.Event()
    stream = PausedStream(b'data: {"delta":"hello"}\n\n', b"data: [DONE]\n\n", hang)
    interrupted = False
    calls = 0

    async def handle(request):
        nonlocal interrupted, calls
        calls += 1
        if before_headers:
            messages.put_nowait({"type": "http.disconnect"})
            try:
                await hang.wait()
            except asyncio.CancelledError:
                interrupted = True
                raise
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    async with service(handle, **SINGLE) as client:
        app = _app(client)
        request = client.build_request("POST", "/v1/responses", json={**BODY, "stream": True})
        messages.put_nowait({"type": "http.request", "body": request.content, "more_body": False})
        received = bytearray()

        async def send(message):
            if message["type"] == "http.response.body":
                received.extend(message["body"])
                if received == stream.first:
                    messages.put_nowait({"type": "http.disconnect"})

        async with asyncio.timeout(3):
            await app(_scope(request), messages.get, send)
        assert calls == 1
        assert interrupted if before_headers else stream.closed
        assert received == (b"" if before_headers else stream.first)
        assert _slots(client) == (0, 0)
        assert (
            app.state.monitor.registry.get_sample_value(
                "autollm_cancellations_total", {"endpoint": "responses"}
            )
            == 1
        )


def _events(index: int) -> bytes:
    events = [
        {
            "type": "response.output_item.added",
            "item": {
                "type": "code_interpreter_call",
                "id": f"ci_{index}",
                "container_id": f"cntr_{index}",
            },
        },
        {
            "type": "response.output_text.annotation.added",
            "annotation": {
                "type": "container_file_citation",
                "container_id": f"cntr_{index}",
                "file_id": f"cfile_{index}",
                "filename": f"chart-{index}.png",
            },
        },
    ]
    return b"".join(f"data: {json.dumps(event)}\r\n\r\n".encode() for event in events)


def _download(index: int) -> str:
    return f"/v1/containers/cntr_{index}/files/cfile_{index}/content"


async def test_50_active_interpreter_streams_and_50_parallel_downloads(service):
    streams: dict[int, PausedStream] = {}
    files: dict[int, PausedStream] = {}
    release = asyncio.Event()
    ready = asyncio.Barrier(51)
    decisions = 0
    completed = b'data: {"type":"response.completed","response":{"usage":{"input_tokens":2,"output_tokens":1}}}\n\n'

    async def handle(request):
        nonlocal decisions
        if request.method == "POST":
            data = json.loads(request.content)
            match = re.search(r"Chart (\d+)", data["input"])
            assert match
            index = int(match[1])
            if request.url.path.endswith("/decisions"):
                decisions += 1
                return choice("one" if index % 2 == 0 else "two")
            assert request.url.path == "/v1/responses"
            assert data["tools"] == [{"type": "code_interpreter", "container": {"type": "auto"}}]
            assert index not in streams
            streams[index] = stream = PausedStream(_events(index), completed, release, ready)
            mime = "text/event-stream"
        else:
            index = int(request.url.path.split("cntr_")[1].split("/")[0])
            assert request.url.path == _download(index)
            assert index not in files
            prefix = b"\x89PNG\r\n\x1a\n" + bytes([index]) * 64
            files[index] = stream = PausedStream(prefix, b"\x00\xff", release, ready)
            mime = "image/png"
        key = "first-key" if index % 2 == 0 else "second-key"
        assert request.headers["authorization"] == f"Bearer {key}"
        return httpx.Response(200, headers={"content-type": mime}, stream=stream)

    async with service(handle) as client:
        async with asyncio.timeout(15), asyncio.TaskGroup() as group:
            generations = [
                group.create_task(
                    client.post(
                        "/v1/responses",
                        json={
                            "model": "auto",
                            "stream": True,
                            "input": f"Chart {i}",
                            "tools": [{"type": "code_interpreter", "container": {"type": "auto"}}],
                        },
                    )
                )
                for i in range(50)
            ]
            await ready.wait()
            assert _slots(client) == (50, 0)
            # A citation must already be usable. Crossing accounts must fail locally.
            wrong = await client.get("/v1/containers/cntr_1/files/cfile_0/content")
            assert wrong.status_code == 400
            downloads = [group.create_task(client.get(_download(i))) for i in range(50)]
            await ready.wait()
            assert _slots(client) == (100, 0)
            assert not any(task.done() for task in generations + downloads)
            release.set()
        assert decisions == 50
        assert _slots(client) == (0, 0)
        for i in range(50):
            response = generations[i].result()
            download = downloads[i].result()
            assert response.status_code == download.status_code == 200
            assert response.content == _events(i) + completed
            assert download.headers["content-type"] == "image/png"
            assert download.content == files[i].first + files[i].last
            assert streams[i].closed and files[i].closed


async def test_50_concurrent_multipart_uploads_stream_to_the_selected_account(service):
    # A client will not send its last chunk until all upstreams receive their first.
    barrier = asyncio.Barrier(51)
    release = asyncio.Event()

    class Uploads(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer second-key"
            assert request.headers["content-type"] == "multipart/form-data; boundary=boundary"
            assert isinstance(request.stream, httpx.AsyncByteStream)
            chunks = aiter(request.stream)
            first = await anext(chunks)
            number = int(first.rsplit(b"\r\n", 1)[-1])
            await barrier.wait()
            rest = b"".join([part async for part in chunks])
            assert rest == f" body {number}\r\n--boundary--\r\n".encode()
            return httpx.Response(200, json={"id": f"file-{number}"})

    async def body(index):
        yield (
            b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="x.csv"\r\n\r\n'
            + str(index).encode()
        )
        await release.wait()
        yield f" body {index}\r\n--boundary--\r\n".encode()

    async with service(Uploads()) as client:
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(
                    client.post(
                        "/v1/files",
                        content=body(i),
                        headers={"content-type": "multipart/form-data; boundary=boundary"},
                    )
                )
                for i in range(50)
            ]
            await barrier.wait()
            assert _slots(client) == (50, 0)
            release.set()
        assert _slots(client) == (0, 0)
        assert [task.result().json()["id"] for task in tasks] == [f"file-{i}" for i in range(50)]


@pytest.mark.parametrize("options,limit", [({}, 8), ({"max_json_mib": 32}, 32)])
async def test_inline_files_respect_configured_json_budget(service, options, limit):
    requests = []

    def handle(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"output": []})

    file = {"type": "input_file", "file_data": "data:application/pdf;base64," + "A" * (20 << 20)}
    payload = {"model": "auto", "input": [{"role": "user", "content": [file]}]}
    async with service(handle, **SINGLE, **options) as client:
        inline = await client.post("/v1/responses", json=payload)
        assert inline.status_code == (200 if limit == 32 else 413)
        # Both declared and chunked lengths are bounded before contacting a provider.
        oversized = {"Content-Length": str((limit << 20) + 1)}
        assert (await client.post("/v1/route", headers=oversized, json=BODY)).status_code == 413
        assert (await client.post("/v1/containers", headers=oversized, json={})).status_code == 413
        assert requests == (["/v1/responses"] if limit == 32 else [])


async def test_json_budget_checks_chunks_without_content_length(service):
    async def body():
        yield b" " * (1 << 20)
        yield b"{}"

    async with service(lambda _: pytest.fail("Unexpected request"), max_json_mib=1) as client:
        assert (await client.post("/v1/responses", content=body())).status_code == 413

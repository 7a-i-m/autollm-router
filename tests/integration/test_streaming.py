# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

import json
import logging

import httpx
import pytest
from conftest import choice

from autollm_router.relay import Events


class Fragmented(httpx.AsyncByteStream):
    def __init__(self, raw: bytes):
        self.raw = raw
        self.closed = False

    async def __aiter__(self):
        for byte in self.raw:
            yield bytes([byte])

    async def aclose(self):
        self.closed = True


class Chunks(httpx.AsyncByteStream):
    def __init__(self, raw: bytes, size: int):
        self.raw = raw
        self.size = size

    async def __aiter__(self):
        for start in range(0, len(self.raw), self.size):
            yield self.raw[start : start + self.size]


def sized_event(size: int, end: bytes = b"\n") -> bytes:
    """Build a valid SSE event whose total encoded length equals size."""
    prefix = (
        b"event: response.output_item.done\n"
        b"id: safe-event-id\n"
        b'data: {"type":"response.output_item.done","padding":"'
    )
    prefix = prefix.replace(b"\n", end)
    suffix = b'"}' + 2 * end
    assert size >= len(prefix) + len(suffix)
    event = prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix
    assert len(event) == size
    return event


@pytest.mark.parametrize("end", [b"\r", b"\n", b"\r\n"])
def test_events_resync_after_oversize_line(end):
    parser = Events(limit=32)
    assert list(parser.feed(b"data:" + b"x" * 50000)) == []
    assert not parser.pending and parser.oversized_events == 1
    assert list(parser.feed(end * 2 + b'data: {"ok":true}' + end * 2)) == [{"ok": True}]


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("fragment", [1, 17, 10_000])
@pytest.mark.parametrize("extra", [0, 1])
@pytest.mark.parametrize("end", [b"\r", b"\n", b"\r\n"])
def test_fragmented_event_limit_is_inclusive_and_resynchronizes(editing, fragment, extra, end):
    limit = 128
    first = sized_event(limit + extra, end)
    terminal = b'data: {"type":"response.completed"}\n\n'
    raw = first + terminal
    parser = Events(limit=limit)
    seen = []
    output = bytearray()

    def observe(event):
        seen.append(event["type"])
        return False

    for start in range(0, len(raw), fragment):
        chunk = raw[start : start + fragment]
        if editing:
            output.extend(parser.edit(chunk, observe))
        else:
            seen.extend(event["type"] for event in parser.feed(chunk))

    assert seen == (["response.output_item.done"] if extra == 0 else []) + ["response.completed"]
    assert parser.oversized_events == extra
    assert parser.done
    if editing:
        assert output == raw


@pytest.mark.parametrize("editing", [False, True])
@pytest.mark.parametrize("suffix", [b"\r\r", b"\r\n\r", b"\n\n", b"\n", b""])
def test_final_cr_and_incomplete_events_at_eof(editing, suffix):
    event = b'data: {"type":"response.completed"}' + suffix
    parser = Events(limit=len(event))
    observed = []

    def observe(item):
        observed.append(item["type"])
        return False

    if editing:
        forwarded = parser.edit(event, observe)
    else:
        for item in parser.feed(event):
            observe(item)
        forwarded = event
    assert forwarded + parser.finish(observe, editing=editing) == event
    assert observed == (["response.completed"] if len(suffix) >= 2 else [])
    assert parser.done == bool(observed)
    assert not parser.pending


@pytest.mark.parametrize("response_costs", [False, True])
async def test_configured_event_limit_reports_once_without_leaking(service, caplog, response_costs):
    caplog.set_level(logging.INFO, logger="autollm_router.monitoring")
    secret = b"private-event-marker"
    limit = 1 << 20
    oversized = sized_event(limit + 1).replace(b"x" * len(secret), secret, 1)
    terminal = b'data: {"type":"response.completed"}\n\n'
    raw = oversized + terminal

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Chunks(raw, 16 << 10),
        )

    async with service(
        handle,
        max_sse_event_mib=1,
        response_costs=response_costs,
    ) as client:
        response = await client.post(
            "/v1/responses", json={"model": "auto", "input": "x", "stream": True}
        )

    assert response.content == raw
    records = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "autollm_router.monitoring"
    ]
    assert records[0]["oversized_events"] == 1
    assert records[0]["result"] == "ok"
    assert secret.decode() not in caplog.text


@pytest.mark.parametrize("endpoint", ["chat/completions", "responses"])
async def test_fragmented_multiline_utf8_native_error_and_usage(service, endpoint, caplog):
    caplog.set_level(logging.INFO, logger="autollm_router.monitoring")
    data = (
        ': keep alive\r\nevent: example.custom\r\ndata: {"text":"café 🐍",\r\ndata: "n":1}\r\n\r\n'
        'data: {"usage":{"input_tokens":21,"output_tokens":8}}\n\n'
        'event: error\ndata: {"type":"error","message":"failed"}\n\n'
        "data: [DONE]\n\n"
    ).encode()
    stream = Fragmented(data)
    calls = []

    def handle(request):
        calls.append(request)
        if request.url.path.endswith("/decisions"):
            return choice()
        return httpx.Response(
            200, headers={"content-type": "text/event-stream; charset=utf-8"}, stream=stream
        )

    payload = (
        {"messages": [{"role": "user", "content": "x"}]}
        if endpoint == "chat/completions"
        else {"input": "x"}
    )
    async with service(handle) as c:
        r = await c.post("/v1/" + endpoint, json={"model": "auto", "stream": True, **payload})
        assert r.content == data and stream.closed
        assert "stream_options" not in json.loads(calls[-1].content)
        assert len(calls) == 2
        assert (
            f'autollm_errors_total{{endpoint="{endpoint}"}} 1.0' in (await c.get("/metrics")).text
        )
    (log,) = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "autollm_router.monitoring"
    ]
    assert log["status"] == 200 and log["result"] == "error"
    assert log["usage"][-1]["tokens"]["output"] == 8


async def test_chat_tool_continuation_and_new_turn(service):
    decisions = []
    calls = []

    def handle(request):
        if request.url.path.endswith("/decisions"):
            decisions.append(request)
            return choice("one" if len(decisions) == 1 else "other")
        calls.append(request)
        if len(calls) == 1:
            data = b'data: {"choices":[{"delta":{"tool_calls":[{"type":"function","id":"f1"},{"type":"function","id":"f2"}]}}]}\n\n'
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Fragmented(data)
            )
        return httpx.Response(200, json={"model": "real"})

    history = [{"role": "user", "content": "Look up two values"}]
    async with service(handle) as c:
        assert (
            await c.post(
                "/v1/chat/completions", json={"model": "auto", "stream": True, "messages": history}
            )
        ).is_success
        history.extend(
            [
                {"role": "assistant", "tool_calls": [{"id": "f1"}, {"id": "f2"}]},
                {"role": "tool", "tool_call_id": "f1", "content": "1"},
                {"role": "tool", "tool_call_id": "f2", "content": "2"},
            ]
        )
        assert (
            await c.post("/v1/chat/completions", json={"model": "auto", "messages": history})
        ).is_success
        assert len(decisions) == 1 and calls[1].headers["authorization"] == "Bearer first-key"
        assert json.loads(calls[1].content)["messages"] == history
        history.extend(
            [{"role": "assistant", "content": "3"}, {"role": "user", "content": "New topic"}]
        )
        # Send a self-contained textual history after the tool exchange.
        assert (
            await c.post("/v1/chat/completions", json={"model": "auto", "messages": history[-2:]})
        ).is_success
        assert len(decisions) == 2 and "authorization" not in calls[-1].headers


async def test_billed_usage_from_every_attempt(service, caplog):
    caplog.set_level(logging.INFO, logger="autollm_router.monitoring")
    counts = iter([7, 11, 19])

    def handle(request):
        count = next(counts)
        data = {"usage": {"input_tokens": count, "output_tokens": 3}}
        if count == 7:
            return httpx.Response(429, json=data)
        if count == 11:
            return httpx.Response(429, json=data)
        return httpx.Response(200, json=data)

    async with service(handle, fallback=["one", "two"]) as c:
        response = await c.post("/v1/responses", json={"model": "auto", "input": "x"})
    (log,) = [
        json.loads(record.message)
        for record in caplog.records
        if record.name == "autollm_router.monitoring"
    ]
    assert response.is_success
    assert [u["tokens"]["input"] for u in log["usage"]] == [7, 11, 19]
    assert [u["provider"] for u in log["usage"]] == ["decider", "a", "b"]


@pytest.mark.parametrize("token", [True, False])
async def test_ttft_excludes_non_output_events(service, token):
    data = b': keep-alive\n\ndata: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
    if token:
        data += b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
    data += b"data: [DONE]\n\n"

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Fragmented(data)
        )

    async with service(handle) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "Test"}],
                "stream": True,
            },
        )
        assert response.content == data
        assert ("autollm_ttft_seconds_count" in (await client.get("/metrics")).text) == token


@pytest.mark.parametrize(
    ("endpoint", "terminal"),
    [
        ("responses", b'data: {"type":"response.completed"}\n\n'),
        ("chat/completions", b"data: [DONE]\n\n"),
    ],
)
@pytest.mark.parametrize("complete", [True, False])
async def test_clean_eof_needs_a_terminal_event(service, endpoint, terminal, complete, caplog):
    caplog.set_level(logging.INFO, logger="autollm_router.monitoring")
    if endpoint == "responses":
        payload = {"input": "hello"}
        raw = b'data: {"type":"response.output_text.delta","delta":"Hello"}\n\n'
    else:
        payload = {"messages": [{"role": "user", "content": "hello"}]}
        raw = b'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n'
    if complete:
        raw += terminal

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice()
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Fragmented(raw)
        )

    async with service(handle) as c:
        response = await c.post(
            "/v1/" + endpoint, json={"model": "auto", "stream": True, **payload}
        )
    assert response.content == raw
    (log,) = [
        json.loads(r.message) for r in caplog.records if r.name == "autollm_router.monitoring"
    ]
    assert log["result"] == ("ok" if complete else "error")


async def test_download_preserves_raw_utf8_filename(service):
    filename = 'attachment; filename="測定.csv"'.encode()

    def handle(request):
        if request.method == "POST":
            return httpx.Response(200, json={"id": "file_a"})
        return httpx.Response(200, headers=[(b"Content-Disposition", filename)], content=b"sample")

    async with service(handle) as client:
        uploaded = await client.post("/v1/files", files={"file": ("demo.csv", b"sample")})
        assert uploaded.is_success
        result = await client.get("/v1/files/file_a/content")
        assert result.content == b"sample"
        assert (b"content-disposition", filename) in result.headers.raw


@pytest.mark.parametrize("end", [b"\r", b"\n", b"\r\n"])
def test_edit_preserves_framing_and_unmodified_events(end):
    def edit(event):
        if "n" not in event:
            return False
        event["n"] += 1
        return True

    prefix = end.join([b": keep-alive", b"", b"data: bad", b"", b'data: {"d":1}', b"", b""])
    fields = end.join([b"event: test", b"id: 7", b""])
    body = end.join([b'data: {"n":', b"data: 1}", b"", b""])
    raw = prefix + fields + body + b"data: [DONE]" + end * 2
    expected = raw.replace(body, b'data: {"n":2}' + end * 2)
    for size in (1, 7, len(raw)):
        parser = Events(limit=128)
        result = b"".join(parser.edit(raw[i : i + size], edit) for i in range(0, len(raw), size))
        assert result == expected
        assert parser.done and not parser.pending


@pytest.mark.parametrize("split", [False, True])
def test_edit_sends_complete_crlf_before_the_next_event(split):
    parser = Events()
    raw = b'data: {"n":1}\r\n\r\n'
    first, second = (raw[:-1], raw[-1:]) if split else (b"", raw)
    output = parser.edit(first, lambda _: False)
    output += parser.edit(second + b"data: ", lambda _: False)
    assert output == raw
    assert parser.pending == b"data: "


def test_edit_preserves_blank_line_after_mixed_line_endings():
    raw = b'data: {"n":\rdata: 1}\n\n'
    edited = Events().edit(raw, lambda _: True)
    assert list(Events().feed(edited)) == [{"n": 1}]

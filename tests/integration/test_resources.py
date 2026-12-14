# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Native Files, Containers, Responses and agent loops through two isolated accounts."""

import json

import httpx
import pytest
from conftest import choice

from autollm_router.affinity import Affinity, Owner
from autollm_router.provider import Error


def test_collision_expiry_and_eviction_fail_closed():
    cache = Affinity(capacity=2)
    cache.add("file", "same", Owner("a"))
    cache.add("file", "same", Owner("b"))
    cache.add("file", "same", Owner("a"))
    with pytest.raises(Error):
        cache.get("file", "same")
    cache.add("file", "second", Owner("a"))
    cache.add("file", "third", Owner("a"))
    assert len(cache.entries) == 2 and ("file", "same") not in cache.entries
    expired = Affinity(ttl=0)
    expired.add("file", "old", Owner("a"))
    with pytest.raises(Error):
        expired.get("file", "old")


async def test_upload_container_pagination_and_deletion(service):
    requests = []

    def handle(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer second-key"
        path = request.url.path
        if request.method == "DELETE":
            return httpx.Response(204)
        if path.endswith("/content"):
            return httpx.Response(
                200,
                content=b"\x00\x80PNG",
                headers={
                    "content-type": "image/png",
                    "content-disposition": 'attachment; filename="out.png"',
                },
            )
        if path == "/v1/files":
            assert "multipart/form-data" in request.headers["content-type"]
            assert b"user_data" in request.content and b"row1" in request.content
            return httpx.Response(200, json={"id": "file-x"})
        if path == "/v1/containers":
            assert json.loads(request.content) == {
                "name": "csv",
                "file_ids": ["file-x"],
                "memory_limit": "4g",
            }
            return httpx.Response(201, json={"id": "box", "memory_limit": "4g"})
        if path.endswith("/files"):
            if request.method == "GET":
                assert request.url.query == b"limit=10&after=cf1"
                return httpx.Response(200, json={"data": [{"id": "cf3", "container_id": "box"}]})
            if request.headers["content-type"] == "application/json":
                assert json.loads(request.content) == {"file_id": "file-x"}
                return httpx.Response(200, json={"id": "cf1"})
            assert request.headers["idempotency-key"] == "stable-upload-key"
            assert "openai-organization" not in request.headers
            assert b"row2" in request.content
            return httpx.Response(200, json={"id": "cf2"})
        return httpx.Response(200, json={"id": path.split("/")[-1]})

    async with service(handle) as c:
        assert (
            await c.post(
                "/v1/files", data={"purpose": "user_data"}, files={"file": ("in.csv", b"row1")}
            )
        ).is_success
        root = "/v1/files/file-x"
        box = "/v1/containers/box"
        files = box + "/files"
        assert (await c.get(root)).json()["id"] == "file-x"
        assert (await c.get(root + "/content")).content == b"\x00\x80PNG"
        created = await c.post(
            "/v1/containers", json={"name": "csv", "file_ids": ["file-x"], "memory_limit": "4g"}
        )
        assert created.status_code == 201
        assert (await c.get(box)).is_success
        assert (await c.post(files, json={"file_id": "file-x"})).is_success
        uploaded = await c.post(
            files,
            files={"file": ("extra.csv", b"row2")},
            headers={"Idempotency-Key": "stable-upload-key", "OpenAI-Organization": "other"},
        )
        assert uploaded.is_success
        assert (await c.get(files + "?limit=10&after=cf1")).is_success
        assert (await c.get(files + "/cf2")).is_success
        download = await c.get(files + "/cf3/content")
        assert download.headers["content-disposition"] == 'attachment; filename="out.png"'
        assert download.content == b"\x00\x80PNG"
        for url in (files + "/cf1", box, root):
            assert (await c.delete(url)).status_code == 204
            expected = 404 if url == box else 400
            assert (await c.get(url)).status_code == expected
        assert (await c.get(files + "/cf2")).status_code == 400
        assert len(requests) == 13


async def test_native_interpreter_affinity_and_expiration(service):
    decision_count = 0
    calls = []

    def handle(request):
        nonlocal decision_count
        if request.url.path.endswith("/decisions"):
            decision_count += 1
            return choice("one")
        calls.append(request)
        if request.url.path == "/v1/files":
            assert request.headers["authorization"] == "Bearer second-key"
            return httpx.Response(200, json={"id": "other-file"})
        assert request.headers["authorization"] == "Bearer first-key"
        if request.url.path.endswith("/containers/cntr_1"):
            return httpx.Response(404, json={"error": {"code": "container_expired"}})
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=b"PNG")
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json={"id": "copy"})
        return httpx.Response(
            200,
            json={
                "id": "resp_1",
                "output": [
                    {"type": "code_interpreter_call", "id": "ci_1", "container_id": "cntr_1"},
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "annotations": [
                                    {
                                        "type": "container_file_citation",
                                        "file_id": "cf_1",
                                        "container_id": "cntr_1",
                                        "filename": "result.png",
                                    }
                                ],
                            }
                        ],
                    },
                ],
            },
        )

    def generation(container):
        return {
            "model": "auto",
            "input": "Plot",
            "tool_choice": {"type": "code_interpreter"},
            "tools": [{"type": "code_interpreter", "container": container}],
        }

    async with service(handle) as c:
        body = generation(
            {"type": "auto", "memory_limit": "4g", "network_policy": {"type": "disabled"}}
        )
        output = (await c.post("/v1/responses", json=body)).json()["output"]
        assert json.loads(calls[-1].content) == {
            **body,
            "model": "gpt-6-luna",
            "reasoning": {"effort": "none"},
        }
        cid = output[0]["container_id"]
        assert output[1]["content"][0]["annotations"][0]["filename"] == "result.png"
        root = f"/v1/containers/{cid}"
        assert (await c.get(f"{root}/files/cf_1/content")).content == b"PNG"
        assert (await c.post("/v1/responses", json=generation(cid))).is_success
        assert (await c.post("/v1/files", files={"file": ("x.csv", b"test")})).is_success
        assert (await c.post(f"{root}/files", json={"file_id": "other-file"})).status_code == 400
        bad = generation(cid) | {"input": [{"type": "input_file", "file_id": "other-file"}]}
        assert (await c.post("/v1/responses", json=bad)).status_code == 400
        assert (await c.post("/v1/responses", json=generation("unknown"))).status_code == 400
        expired = await c.get(root)
        assert expired.status_code == 404 and expired.json()["error"]["code"] == "container_expired"
        assert len(calls) == 5 and decision_count == 1


async def test_opaque_state_and_function_results_remain_pinned(service):
    decisions = []
    requests = []
    item = {"type": "reasoning", "id": "rs_1", "encrypted_content": "private", "summary": []}

    def handle(request):
        if request.url.path.endswith("/decisions"):
            decisions.append(request)
            return choice("one" if len(decisions) == 1 else "two")
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json={"id": "other"})
        requests.append(request)
        if request.method == "DELETE":
            return httpx.Response(200, json={"deleted": True})
        if request.headers["authorization"] == "Bearer second-key":
            return httpx.Response(200, json={"id": "r2"})
        return httpx.Response(
            200,
            json={
                "id": "r1",
                "output": [
                    item,
                    {
                        "type": "function_call",
                        "call_id": "call1",
                        "id": "fc1",
                        "name": "lookup",
                        "arguments": "{}",
                    },
                ],
            },
        )

    async with service(handle) as c:
        payload = {
            "model": "auto",
            "input": "Begin",
            "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
        }
        assert (await c.post("/v1/responses", json=payload)).is_success
        await c.post("/v1/files", files={"file": ("a", b"test")})
        result = {"type": "function_call_output", "call_id": "call1", "output": "done"}
        for continuation in (
            {"previous_response_id": "r1"},
            {"input": [item, result]},
            {"input": [{"type": "item_reference", "id": "fc1"}]},
        ):
            response = await c.post("/v1/responses", json={**payload, **continuation})
            assert response.is_success
            assert json.loads(requests[-1].content)["input"] == continuation.get("input", "Begin")
        for content in (
            [{**item, "encrypted_content": "unknown"}],
            [{**result, "output": [{"type": "input_file", "file_id": "other"}]}],
            [{"type": "item_reference", "id": "bogus"}],
        ):
            assert (
                await c.post("/v1/responses", json={**payload, "input": content})
            ).status_code == 400
        assert (await c.get("/v1/responses/r1")).is_success
        assert (await c.post("/v1/responses/r1/cancel")).is_success
        assert (await c.delete("/v1/responses/r1")).is_success
        assert (await c.get("/v1/responses/r1")).status_code == 400
        assert len(decisions) == 1 and len(requests) == 7
        assert all(r.headers["authorization"] == "Bearer first-key" for r in requests)
        assert (await c.post("/v1/responses", json=payload)).json()["id"] == "r2"
        assert len(decisions) == 2


def test_history_after_router_restart():
    fresh = Affinity()
    user = {"role": "user", "content": "Continue"}
    call = {"type": "function_call", "name": "skill", "arguments": "{}", "call_id": "old"}
    result = {"type": "function_call_output", "output": "done", "call_id": "old"}
    assert fresh.constraints({"input": [call, result, user]}) is None
    for items in (
        [user, call, result],
        [result, user],
        [call, user],
        [call, result, result, user],
        [call, result | {"output": [{"type": "input_file", "file_id": "other"}]}, user],
        [call | {"id": "fc_old"}, result, user],
    ):
        with pytest.raises(Error):
            fresh.constraints({"input": items})


async def test_completed_responses_call_history_does_not_pin_a_new_user_turn(service):
    decisions = []
    requests = []
    reasoning = {"type": "reasoning", "id": "rs_history", "encrypted_content": "secret"}
    call = {
        "type": "function_call",
        "call_id": "call_history",
        "name": "lookup",
        "arguments": "{}",
    }
    result = {"type": "function_call_output", "call_id": "call_history", "output": "done"}

    def handle(request):
        if request.url.path.endswith("/decisions"):
            decisions.append(request)
            return choice("one" if len(decisions) == 1 else "two")
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "id": "response_history",
                    "output": [
                        reasoning,
                        call | {"id": "fc_history"},
                        {
                            "type": "code_interpreter_call",
                            "id": "ci_history",
                            "container_id": "cntr_history",
                        },
                    ],
                },
            )
        return httpx.Response(200, json={"id": f"response_{len(requests)}", "output": []})

    payload = {
        "model": "auto",
        "tools": [{"type": "function", "name": "lookup", "parameters": {"type": "object"}}],
    }
    new_user = {"role": "user", "content": "Start a separate task."}
    async with service(handle) as client:
        assert (
            await client.post("/v1/responses", json=payload | {"input": "Use lookup"})
        ).is_success

        portable = await client.post(
            "/v1/responses", json=payload | {"input": [call, result, new_user]}
        )
        assert portable.is_success
        assert requests[-1].headers["authorization"] == "Bearer second-key"

        pinned_inputs = (
            [call, new_user],
            [call, result, new_user, call, result],
            [call | {"id": "fc_history"}, result, new_user],
            [reasoning, call, result, new_user],
        )
        for input_items in pinned_inputs:
            response = await client.post("/v1/responses", json=payload | {"input": input_items})
            assert response.is_success
            assert requests[-1].headers["authorization"] == "Bearer first-key"

        constrained = await client.post(
            "/v1/responses",
            json=payload
            | {
                "input": [call, result, new_user],
                "tools": [{"type": "code_interpreter", "container": "cntr_history"}],
            },
        )
        assert constrained.is_success
        assert requests[-1].headers["authorization"] == "Bearer first-key"
        assert len(decisions) == 2


async def test_unknown_container_lookup_is_not_found_but_references_remain_invalid(service):
    async with service(lambda _: pytest.fail("unexpected network")) as client:
        missing = await client.get("/v1/containers/cntr_unknown")
        assert missing.status_code == 404
        assert "container ownership" in missing.json()["error"]["message"]

        generation = await client.post(
            "/v1/responses",
            json={
                "model": "auto",
                "input": "Continue",
                "tools": [{"type": "code_interpreter", "container": "cntr_unknown"}],
            },
        )
        assert generation.status_code == 400


@pytest.mark.parametrize("stream", [False, True])
async def test_file_search_results_belong_to_the_search_account(service, stream):
    result = {"file_id": "found", "text": "Answer", "attributes": {"file_id": "metadata"}}
    item = {
        "type": "file_search_call",
        "id": "search",
        "status": "completed",
        "queries": ["question"],
        "results": [result],
    }
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/decisions"):
            return choice("one")
        if request.url.path == "/v1/files":
            assert request.headers["authorization"] == "Bearer second-key"
            return httpx.Response(200, json={"id": "other"})
        assert request.headers["authorization"] == "Bearer first-key"
        if request.method == "GET":
            return httpx.Response(200, content=b"file")
        if json.loads(request.content).get("stream"):
            event = {"type": "response.output_item.done", "item": item}
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text=f'data: {json.dumps(event)}\n\ndata: {{"type":"response.completed"}}\n\n',
            )
        return httpx.Response(200, json={"output": [item]})

    async with service(handle) as client:
        payload = {"model": "auto", "input": "Search", "include": ["file_search_call.results"]}
        url = "/v1/responses"
        assert (await client.post(url, json=payload | {"stream": stream})).is_success
        assert (await client.get("/v1/files/found/content")).content == b"file"
        assert (await client.get("/v1/files/metadata")).status_code == 400
        assert (await client.post("/v1/files", files={"file": ("a", b"x")})).is_success
        assert (await client.post(url, json=payload | {"input": [item]})).is_success
        for fid in ("unknown", "other"):
            changed = item | {"results": [{"file_id": fid}]}
            response = await client.post(url, json=payload | {"input": [changed]})
            assert response.status_code == 400
        assert calls == ["/edge/decisions", url, "/v1/files/found/content", "/v1/files", url]


async def test_unknown_resources_and_disallowed_paths_are_local(service):
    async with service(lambda _: pytest.fail("unexpected network")) as c:
        for path in ("files", "containers", "models/auto", "files/a%2Fb", "https://other.example"):
            assert (await c.get("/v1/" + path)).status_code in (404, 405)
        for data in (
            {"previous_response_id": "fake"},
            {"tools": [{"type": "file_search", "vector_store_ids": ["unknown"]}]},
            {"messages": 4},
        ):
            assert (
                await c.post("/v1/responses", json={"model": "auto", "input": "hello", **data})
            ).status_code == 400
        assert (await c.post("/v1/files", json={})).status_code == 400
        assert (await c.post("/v1/containers", json={"file_ids": ["fake"]})).status_code == 400


async def test_approval_and_cache_comparison_stay_with_issuer(service):
    calls = []
    approval = {
        "type": "mcp_approval_request",
        "id": "mcpr_1",
        "name": "lookup",
        "server_label": "demo",
        "arguments": "{}",
    }

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice("two" if calls else "one")
        calls.append(request.headers["authorization"])
        if len(calls) == 1:
            return httpx.Response(200, json={"id": "resp_a", "output": [approval]})
        return httpx.Response(200, json={"id": f"resp_{len(calls)}", "output": []})

    request = {"model": "auto", "input": "Look up the record."}
    approval_result = {
        "type": "mcp_approval_response",
        "approval_request_id": "mcpr_1",
        "approve": True,
    }
    comparison = {"prompt_cache_options": {"comparison_response_id": "resp_a"}}
    async with service(handle) as client:
        for fields in ({}, {"input": [approval_result]}, comparison, {}):
            response = await client.post("/v1/responses", json=request | fields)
            assert response.is_success
        assert calls == ["Bearer first-key"] * 3 + ["Bearer second-key"]
        # Neither field may bypass unknown or conflicting ownership checks.
        for fields in (
            {"input": [approval_result | {"approval_request_id": "unknown"}]},
            {"prompt_cache_options": {"comparison_response_id": "unknown"}},
            {"previous_response_id": "resp_4", "input": [approval_result]},
            {"previous_response_id": "resp_4", **comparison},
        ):
            response = await client.post("/v1/responses", json=request | fields)
            assert response.status_code == 400
        assert len(calls) == 4


@pytest.mark.parametrize("stream", [False, True])
async def test_chat_custom_tool_roundtrip(service, stream):
    call = {"id": "c1", "type": "custom", "custom": {"name": "demo", "input": "hello"}}
    message = {"role": "assistant", "tool_calls": [call]}

    def handle(request):
        assert request.headers["authorization"] == "Bearer first-key"
        if json.loads(request.content).get("stream"):
            delta = {"choices": [{"delta": message}]}
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(delta)}\n\ndata: [DONE]\n\n".encode(),
            )
        return httpx.Response(200, json={"choices": [{"message": message}]})

    messages: list[dict] = [{"role": "user", "content": "Run demo"}]
    tools = [{"type": "custom", "custom": {"name": "demo"}}]
    request = {"model": "auto", "messages": messages, "tools": tools}
    async with service(handle) as client:
        endpoint = "/v1/chat/completions"
        response = await client.post(endpoint, json=request | {"stream": stream})
        assert response.is_success and "c1" in response.text
        messages.extend([message, {"role": "tool", "tool_call_id": "c1", "content": "ok"}])
        assert (await client.post(endpoint, json=request)).is_success


async def test_citation_visible_at_part_done(service):
    annotation = {
        "type": "container_file_citation",
        "container_id": "cntr_a",
        "file_id": "file_a",
        "filename": "chart.png",
        "start_index": 0,
        "end_index": 8,
    }
    frame = {
        "type": "response.content_part.done",
        "item_id": "msg_a",
        "content_index": 0,
        "output_index": 0,
        "sequence_number": 2,
        "part": {"type": "output_text", "text": "Download", "annotations": [annotation]},
    }

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps(frame)}\n\n".encode()
            # The client can download as soon as this part arrives, before response.completed.
            download = await client.get("/v1/containers/cntr_a/files/file_a/content")
            assert download.content == b"chart"
            yield b'data: {"type":"response.completed"}\n\n'

    def handle(request):
        if request.url.path.endswith("/decisions"):
            return choice("one")
        assert request.headers["authorization"] == "Bearer first-key"
        if request.method == "GET":
            return httpx.Response(200, content=b"chart")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Stream())

    async with service(handle) as client:
        payload = {"model": "auto", "input": "Plot this.", "stream": True}
        response = await client.post("/v1/responses", json=payload)
        assert "file_a" in response.text and "response.completed" in response.text

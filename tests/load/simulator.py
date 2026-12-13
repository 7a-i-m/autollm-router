# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Loopback-only synthetic upstream. Neither executes code nor contacts a provider."""

import asyncio
import json
import os
from collections.abc import AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

app = FastAPI()
name = os.environ["SIM_NAME"]
delay = float(os.environ["SIM_DELAY"])
gate = asyncio.Event()
usage = {"input_tokens": 20, "output_tokens": 8, "total_tokens": 28}


@app.get("/ready")
async def ready():
    return {"name": name}


@app.post("/release")
async def release():
    global gate
    gate.set()
    gate = asyncio.Event()


@app.post("/v1/decisions")
async def decide(request: Request):
    evidence = str((await request.json())["input"])
    choice = "beta" if "beta-" in evidence else "alpha"
    await asyncio.sleep(0.01)
    return {
        "answers": [{"name": "route", "type": "choice", "choice": choice, "confidence": 0.85}],
        "usage": usage,
    }


def frame(data: dict) -> bytes:
    return f"data: {json.dumps(data)}\n\n".encode()


@app.post("/v1/chat/completions")
@app.post("/v1/responses")
async def generate(request: Request):
    payload = await request.json()
    chat = "messages" in payload
    key = payload["messages"][0]["content"] if chat else payload["input"]
    model = payload["model"]
    if not key.startswith(f"{name}-") or model != f"{name}-model":
        raise HTTPException(400, "Incorrect destination")
    if "refuse" in key:
        raise HTTPException(400, "Synthetic refusal")
    barrier = gate

    async def events() -> AsyncIterator[bytes]:
        cid = f"cntr-{key}"
        if chat:
            yield frame({"model": model, "choices": [{"delta": {"content": key}}]})
        else:
            yield frame(
                {
                    "type": "response.output_item.added",
                    "item": {
                        "type": "code_interpreter_call",
                        "id": f"ci-{key}",
                        "container_id": cid,
                    },
                }
            )
            yield frame(
                {
                    "type": "response.output_text.annotation.added",
                    "annotation": {
                        "type": "container_file_citation",
                        "container_id": cid,
                        "file_id": f"file-{key}",
                        "filename": "result.csv",
                    },
                }
            )
        if "hold" in key:
            await asyncio.wait_for(barrier.wait(), 20)
        if "abort" in key:
            yield frame({"type": "error", "error": {"message": "simulated failure"}})
            return
        await asyncio.sleep(delay)
        if chat:
            yield frame({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 8}})
            yield b"data: [DONE]\n\n"
        else:
            yield frame({"type": "response.code_interpreter_call_code.delta", "delta": key})
            yield frame(
                {
                    "type": "response.completed",
                    "response": {"id": f"resp-{key}", "model": model, "usage": usage},
                }
            )

    return StreamingResponse(events(), media_type="text/event-stream")


@app.get("/v1/containers/{container}/files/{file}/content")
async def content(container: str, file: str):
    key = container.removeprefix("cntr-")
    if not key.startswith(f"{name}-") or file != f"file-{key}":
        raise HTTPException(404, "Wrong account or container")
    barrier = gate

    async def chunks() -> AsyncIterator[bytes]:
        yield b"request\n"
        await asyncio.wait_for(barrier.wait(), 20)
        yield f"{key}\n".encode()

    return StreamingResponse(chunks(), media_type="text/csv")

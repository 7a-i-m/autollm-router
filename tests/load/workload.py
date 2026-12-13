# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

import json


def generation(chat: bool, key: str) -> tuple[str, dict]:
    body = {"model": "auto", "stream": True}
    if chat:
        body.update(
            messages=[{"role": "user", "content": key}],
            stream_options={"include_usage": True},
        )
        return "/v1/chat/completions", body
    body.update(input=key, tools=[{"type": "code_interpreter", "container": {"type": "auto"}}])
    return "/v1/responses", body


def verify(events: list[str], chat: bool, key: str):
    if chat:
        assert len(events) == 3
        assert json.loads(events[0])["choices"][0]["delta"]["content"] == key
        assert "usage" in json.loads(events[1])
        assert events[2] == "[DONE]"
    else:
        assert len(events) == 4
        assert json.loads(events[0])["item"]["container_id"] == f"cntr-{key}"
        assert json.loads(events[1])["annotation"]["file_id"] == f"file-{key}"
        assert json.loads(events[2]) == {
            "type": "response.code_interpreter_call_code.delta",
            "delta": key,
        }
        assert json.loads(events[3])["response"]["id"] == f"resp-{key}"

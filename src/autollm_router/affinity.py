# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Short-lived account and agent-turn ownership. No conversation content."""

from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from time import monotonic
from typing import Any

from .monitoring import Trace
from .provider import Error


@dataclass(frozen=True)
class Owner:
    provider: str
    configuration: str | None = None
    parent: str | None = None


def objects(value: object, fields: tuple[str, ...]) -> Iterator[dict]:
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            yield node
            stack.extend(node[k] for k in fields if k in node)


def digest(value: str) -> str:
    return sha256(value.encode()).hexdigest()


class Affinity:
    def __init__(self, capacity: int = 50_000, ttl: int = 86_400):
        self.entries: OrderedDict[tuple[str, str], tuple[float, Owner | None]] = OrderedDict()
        self.capacity = capacity
        self.ttl = ttl

    def add(self, kind: str, key: object, owner: Owner) -> None:
        if not isinstance(key, str) or not 0 < len(key) <= 512:
            return
        now = monotonic()
        existing = self.entries.pop((kind, key), None)
        # Do not resolve an upstream ID collision by choosing the last writer.
        collision = existing and existing[0] > now and existing[1] != owner
        self.entries[kind, key] = (now + self.ttl, None if collision else owner)
        if len(self.entries) > self.capacity:
            self.entries.popitem(last=False)

    def get(self, kind: str, key: Any, parent: str | None = None) -> Owner:
        if isinstance(key, str) and (record := self.entries.get((kind, key))):
            expires, owner = record
            if expires > monotonic() and owner and owner.parent == parent:
                return owner
        raise Error(f"Unknown, expired or ambiguous {kind} ownership")

    def discard(self, kind: str, key: str) -> None:
        self.entries.pop((kind, key), None)

    def constraints(self, payload: dict) -> Owner | None:
        """Resolve remote state before any provider, including Decisions, sees evidence."""
        owners: set[Owner] = set()
        if (previous := payload.get("previous_response_id")) is not None:
            owners.add(self.get("response", previous))
        conv = payload.get("conversation")
        if conv is not None:
            owners.add(self.get("conversation", conv.get("id") if isinstance(conv, dict) else conv))
        if isinstance(payload.get("prompt"), dict) and payload["prompt"].get("id"):
            owners.add(self.get("prompt", payload["prompt"]["id"]))

        fields = (
            "input",
            "output",
            "environment",
            "input_image_mask",
            "messages",
            "content",
            "file",
            "tools",
            "tool_resources",
            "container",
            "attachments",
            "image_file",
            "code_interpreter",
            "file_search",
            "annotations",
            "tool_choice",
            "variables",
            "prompt",
        )
        for node in objects(payload, fields):
            encrypted = node.get("encrypted_content")
            if isinstance(encrypted, str):
                owners.add(self.get("encrypted state", digest(encrypted)))
            container = node.get("container_id")
            if isinstance(node.get("container"), str):
                container = node["container"]
            if container is not None:
                owners.add(self.get("container", container))
            if node.get("file_id") is not None:
                kind = "container file" if container else "file"
                owners.add(self.get(kind, node["file_id"], container))
            for field, kind in [("file_ids", "file"), ("vector_store_ids", "vector store")]:
                ids = node.get(field)
                if ids is not None:
                    if not isinstance(ids, list):
                        raise Error("Expected a list of resource IDs")
                    owners.update(self.get(kind, i) for i in ids)
            if node.get("vector_store_id") is not None:
                owners.add(self.get("vector store", node["vector_store_id"]))

        items = payload.get("input")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("id"):
                    owners.add(self.get("item", item["id"]))
                if item.get("call_id"):
                    owners.add(self.get("call", item["call_id"]))
        # A complete, textual Chat history becomes portable at the next user turn.
        messages = payload.get("messages", [])
        if not isinstance(messages, list):
            raise Error("Expected a messages array", param="messages")
        for message in reversed(messages):
            if not isinstance(message, dict):
                continue
            if message.get("role") == "user":
                break
            if message.get("tool_call_id"):
                owners.add(self.get("call", message["tool_call_id"]))
            calls = message.get("tool_calls") or []
            if not isinstance(calls, list):
                raise Error("Expected a tool_calls array", param="messages")
            for call in calls:
                if isinstance(call, dict):
                    owners.add(self.get("call", call.get("id")))

        providers = {owner.provider for owner in owners}
        pins = {owner.configuration for owner in owners if owner.configuration}
        if len(providers) > 1 or len(pins) > 1:
            raise Error("Conflicting resource or tool ownership")
        return Owner(providers.pop(), next(iter(pins), None)) if providers else None

    def observe(self, data: dict, provider: str, trace: Trace) -> None:
        """Only inspect protocol fields, never arbitrary model text, JSON or metadata."""
        account = Owner(provider)
        pin = Owner(provider, trace.selected)
        response = data.get("response", data)
        if isinstance(response, dict):
            if trace.endpoint in ("responses", "response_resource"):
                self.add("response", response.get("id"), pin)
            conversation = response.get("conversation")
            if isinstance(conversation, dict):
                self.add("conversation", conversation.get("id"), account)
        fields = (
            "response",
            "output",
            "item",
            "choices",
            "message",
            "delta",
            "content",
            "annotations",
            "annotation",
            "tool_calls",
            "results",
            "data",
        )
        for node in objects(data, fields):
            typ = node.get("type")
            if node is not response and node is not data:
                self.add("item", node.get("id"), pin)
            self.add("item", node.get("item_id"), pin)
            self.add("call", node.get("call_id"), pin)
            if typ == "function" or ("function" in node and "id" in node):
                self.add("call", node.get("id"), pin)
            if isinstance(node.get("encrypted_content"), str):
                self.add("encrypted state", digest(node["encrypted_content"]), pin)
            container = node.get("container_id")
            if isinstance(container, str):
                self.add("container", container, account)
                self.add("container file", node.get("file_id"), Owner(provider, parent=container))
                trace.container(provider, container)
            elif typ in ("file_citation", "file_path", "input_file", "output_file"):
                self.add("file", node.get("file_id"), account)
            self.add("vector store", node.get("vector_store_id"), account)

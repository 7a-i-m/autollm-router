# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Keep follow-up requests on the account that owns their remote state.

The response relay records IDs as the provider returns them. Before the next
request is routed, `constraints` resolves its references into a single owner.
For example, a file upload fixes the provider, while a tool result also needs
the model configuration that issued the call.
"""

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
    """Describe where a resource can be used.

    `provider` identifies a configured account. A `configuration` pins the
    model, effort and tier for an ongoing turn. A container file also records its
    `parent` container so a download must match both IDs.
    """

    provider: str
    configuration: str | None = None
    parent: str | None = None


def objects(value: object, fields: tuple[str, ...]) -> Iterator[dict]:
    """Walk lists and selected protocol fields using an explicit stack.

    Each caller chooses the fields that can contain references. An `id` inside
    arbitrary user metadata or a function's JSON schema has no routing meaning.
    """
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            yield node
            stack.extend(node[k] for k in fields if k in node)


def digest(value: str) -> str:
    """Identify repeated encrypted reasoning without caching the encrypted payload."""
    return sha256(value.encode()).hexdigest()


def search_file_ids(item: dict) -> Iterator[object]:
    """Only file search results carry file IDs, never arbitrary result attributes."""
    results = item.get("results")
    if item.get("type") == "file_search_call" and isinstance(results, list):
        for result in results:
            if isinstance(result, dict) and result.get("file_id") is not None:
                yield result["file_id"]


def completed_history_calls(items: list) -> set[int]:
    """Return positions of self-contained function exchanges from previous turns.

    Only a complete call followed by its output before the latest user message
    is portable. Opaque IDs, encrypted state and resource references are always
    checked separately, even on these items.
    """
    boundary = next(
        (
            i
            for i in reversed(range(len(items)))
            if isinstance(items[i], dict) and items[i].get("role") == "user"
        ),
        0,
    )
    calls: dict[str, int] = {}
    portable: set[int] = set()
    for index in range(boundary):
        item = items[index]
        if not isinstance(item, dict):
            continue
        key = item.get("call_id")
        if not isinstance(key, str) or not key:
            continue
        if (
            item.get("type") == "function_call"
            and isinstance(item.get("name"), str)
            and item["name"]
            and isinstance(item.get("arguments"), str)
        ):
            calls[key] = index
        elif (
            item.get("type") == "function_call_output"
            and isinstance(item.get("output"), (str, list))
            and key in calls
        ):
            portable.update((calls.pop(key), index))
    return portable


class Affinity:
    """Bound the ownership records shared by requests in one proxy process.

    Keys include the resource kind because upstream ID namespaces can overlap.
    Each value holds an expiry time and an owner, or an ambiguous owner marker.
    The cache is local to the service key and disappears on restart.
    """

    def __init__(self, capacity: int = 50_000, ttl: int = 86_400):
        """Limit the record count and lifetime in seconds since the last observation."""
        self.entries: OrderedDict[tuple[str, str], tuple[float, Owner | None]] = OrderedDict()
        self.capacity = capacity
        self.ttl = ttl

    def add(self, kind: str, key: object, owner: Owner) -> None:
        """Record a bounded upstream ID, refreshing its age when seen again."""
        if not isinstance(key, str) or not 0 < len(key) <= 512:
            return
        now = monotonic()
        # Reinserting at the end makes the oldest observation the first to evict.
        existing = self.entries.pop((kind, key), None)
        # If two accounts return the same ID, later requests cannot tell which
        # one the client meant. Keep None even if one account repeats the ID.
        collision = existing and existing[0] > now and existing[1] != owner
        self.entries[kind, key] = (now + self.ttl, None if collision else owner)
        if len(self.entries) > self.capacity:
            self.entries.popitem(last=False)

    def get(self, kind: str, key: Any, parent: str | None = None) -> Owner:
        """Require a live, unambiguous owner and the correct parent for a file."""
        if isinstance(key, str) and (record := self.entries.get((kind, key))):
            expires, owner = record
            if expires > monotonic() and owner and owner.parent == parent:
                return owner
        raise Error(f"Unknown, expired or ambiguous {kind} ownership")

    def discard(self, kind: str, key: str) -> None:
        """Forget a resource after the provider confirms deletion or expiration."""
        self.entries.pop((kind, key), None)

    def constraints(self, payload: dict) -> Owner | None:
        """Combine the request's ownership requirements before calling Decisions.

        Return None for a portable request. Unknown references or conflicting
        owners raise an error before any payload can reach the wrong account.
        """
        owners: set[Owner] = set()
        if (previous := payload.get("previous_response_id")) is not None:
            owners.add(self.get("response", previous))
        cache = payload.get("prompt_cache_options")
        if isinstance(cache, dict) and cache.get("comparison_response_id") is not None:
            owners.add(self.get("response", cache["comparison_response_id"]))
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
            # Code Interpreter accepts a string to reuse a container. The object
            # form requests automatic creation and may contain input file IDs.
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
            portable_calls = completed_history_calls(items)
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                if item.get("id"):
                    owners.add(self.get("item", item["id"]))
                if item.get("call_id") and index not in portable_calls:
                    owners.add(self.get("call", item["call_id"]))
                for file_id in search_file_ids(item):
                    owners.add(self.get("file", file_id))
                # An MCP approval answers the original request item by ID.
                if item.get("approval_request_id") is not None:
                    owners.add(self.get("item", item["approval_request_id"]))
        # Only Chat tool calls since the latest user message pin the current
        # turn. File and encrypted-state constraints above still apply to history.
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

        # A provider-only constraint can coexist with a specific configuration
        # on that account. Each file has already passed its own parent check.
        providers = {owner.provider for owner in owners}
        pins = {owner.configuration for owner in owners if owner.configuration}
        if len(providers) > 1 or len(pins) > 1:
            raise Error("Conflicting resource or tool ownership")
        return Owner(providers.pop(), next(iter(pins), None)) if providers else None

    def observe(self, data: dict, provider: str, trace: Trace) -> None:
        """Learn ownership from a JSON response or one complete SSE event.

        The relay calls this before forwarding bytes so a client can download
        a cited file while the rest of the response is still streaming.
        """
        account = Owner(provider)
        pin = Owner(provider, trace.selected)
        # Responses events can wrap the full response or carry just an item,
        # a delta or a citation. Capture references from either shape.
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
            "part",
            "annotations",
            "annotation",
            "data",
        )
        for node in objects(data, fields):
            typ = node.get("type")
            if node is not response and node is not data:
                self.add("item", node.get("id"), pin)
            self.add("item", node.get("item_id"), pin)
            if typ == "mcp_call":
                self.add("item", node.get("approval_request_id"), pin)
            self.add("call", node.get("call_id"), pin)
            for file_id in search_file_ids(node):
                self.add("file", file_id, account)
            # Chat can stream an ID before the tool's type or arguments arrive.
            if isinstance(node.get("tool_calls"), list):
                for call in node["tool_calls"]:
                    if isinstance(call, dict):
                        self.add("call", call.get("id"), pin)
            if isinstance(node.get("encrypted_content"), str):
                self.add("encrypted state", digest(node["encrypted_content"]), pin)
            container = node.get("container_id")
            if isinstance(container, str):
                self.add("container", container, account)
                self.add("container file", node.get("file_id"), Owner(provider, parent=container))
            elif typ in ("file_citation", "file_path", "input_file", "output_file"):
                self.add("file", node.get("file_id"), account)
            self.add("vector store", node.get("vector_store_id"), account)

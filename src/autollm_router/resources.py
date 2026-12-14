# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Forward file, container and stored Response operations to their owning account.

These requests carry no virtual model to route. Existing references establish
ownership, and the configured fallback order resolves new resource creation.
The relay records returned IDs for future requests.
"""

import re

import httpx
from starlette.requests import Request

from .affinity import Affinity, Owner
from .catalog import Catalog
from .config import Config
from .monitoring import Trace
from .provider import Error, Provider, read_json, upload

# FastAPI registers these paths and methods explicitly. Global listings would
# need to combine resources from accounts that must remain isolated.
ROUTES = {
    "files": ["POST"],
    "files/{file_id}": ["GET", "DELETE"],
    "files/{file_id}/content": ["GET"],
    "containers": ["POST"],
    "containers/{container_id}": ["GET", "DELETE"],
    "containers/{container_id}/files": ["GET", "POST"],
    "containers/{container_id}/files/{file_id}": ["GET", "DELETE"],
    "containers/{container_id}/files/{file_id}/content": ["GET"],
    "responses/{response_id}": ["GET", "DELETE"],
    "responses/{response_id}/cancel": ["POST"],
}


def destination(config: Config, catalog: Catalog, operation: str, owner: Owner | None) -> str:
    """Choose a capable account without consulting the decision model.

    A known owner is mandatory for an existing resource. For a new resource
    with no references, prefer the sole capable provider or the first capable
    provider in the fallback list.
    """
    # Several model configurations can share an account. Count each provider once.
    possible = {
        m.provider
        for m in config.models.values()
        if catalog.supports(config.providers[m.provider].base_url, operation)
    }
    if owner:
        if owner.provider in possible:
            return owner.provider
        raise Error("Owner does not support this operation")
    if len(possible) == 1:
        return possible.pop()
    for name in config.fallback:
        if config.models[name].provider in possible:
            return config.models[name].provider
    raise Error("No compatible provider for resource creation")


async def resource(
    request: Request, provider: Provider, catalog: Catalog, affinity: Affinity, trace: Trace
) -> httpx.Response:
    """Validate references and open the matching upstream resource request.

    Ownership can be constrained by the URL, pagination cursors and files in
    the JSON body. Check that these agree before sending anything upstream.
    """
    params = request.path_params
    # Only substitute single path segments into the route that FastAPI matched.
    if any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,512}", i) for i in params.values()):
        raise Error("Invalid resource identifier")
    path = request.scope["route"].path.removeprefix("/v1/").format(**params)
    operation = path.split("/")[0]
    owner = None
    cid = params.get("container_id")
    if cid:
        try:
            owner = affinity.get("container", cid)
        except Error as exc:
            # A direct container lookup is how clients test whether a reusable
            # workspace survived. Report a missing affinity record as absence so
            # they can create a replacement. Nested operations and generation
            # references remain invalid requests and fail closed.
            if (
                request.method == "GET"
                and request.scope["route"].path == "/v1/containers/{container_id}"
            ):
                raise Error(exc.message, 404) from None
            raise
        # A cursor is itself a file ID. It belongs to one specific container.
        for k, v in request.query_params.multi_items():
            if (
                k in ("after", "before", "file_id")
                and affinity.get("container file", v, cid).provider != owner.provider
            ):
                raise Error("Wrong pagination owner")
    if fid := params.get("file_id"):
        file_owner = affinity.get("container file" if cid else "file", fid, cid)
        if owner and owner.provider != file_owner.provider:
            raise Error("Conflicting file and container owners")
        owner = file_owner
    if rid := params.get("response_id"):
        owner = affinity.get("response", rid)
        # Items discovered on retrieval inherit the original generation's pin.
        trace.selected = owner.configuration

    body = payload = content_type = idempotency_key = None
    if request.method == "POST" and not params.get("response_id"):
        # Preserve the client retry token only for resource creation. Never
        # forward client authorization, organization or other request headers.
        idempotency_key = request.headers.get("idempotency-key")
        if idempotency_key and not (idempotency_key.isascii() and idempotency_key.isprintable()):
            raise Error("Invalid idempotency key")
        media = request.headers.get("content-type", "")
        if path.endswith("files") and media.lower().startswith("multipart/form-data;"):
            # Preserve the multipart boundary and stream the file without staging it.
            content_type = media
            body = upload(request)
        elif operation == "containers":
            payload = await read_json(request, provider.config.max_json_mib << 20)
            references = affinity.constraints(payload)
            if owner and references and references.provider != owner.provider:
                raise Error("Conflicting upload and container owners")
            owner = owner or references
        else:
            raise Error("Expected multipart/form-data")
    trace.provider = destination(provider.config, catalog, operation, owner)
    return await provider.send(
        trace.provider,
        path,
        method=request.method,
        query=request.scope["query_string"],
        content_type=content_type,
        idempotency_key=idempotency_key,
        payload=payload,
        body=body,
    )


def observe_resource(request: Request, data: dict, affinity: Affinity, trace: Trace) -> None:
    """Update ownership from a successful resource response.

    The originating request identifies what was deleted even when the provider
    returns an empty body. Failed requests leave the ownership cache untouched.
    """
    params = request.path_params
    provider = trace.provider
    assert provider
    owner = Owner(provider)
    cid = params.get("container_id")
    fid = params.get("file_id")
    if request.method == "DELETE":
        if fid:
            affinity.discard("container file" if cid else "file", fid)
        elif cid:
            affinity.discard("container", cid)
        else:
            affinity.discard("response", params["response_id"])
    elif trace.endpoint == "files":
        affinity.add("file", data.get("id"), owner)
    elif trace.endpoint == "response_resource":
        affinity.observe(data, provider, trace)
    elif cid and (fid or request.scope["route"].path.endswith("/files")):
        # A listing wraps records in data. Uploads and metadata reads return one
        # record directly. Both can reveal a previously unseen container file.
        files = data.get("data", [data])
        if isinstance(files, list):
            for record in files:
                if isinstance(record, dict) and record.get("container_id", cid) == cid:
                    affinity.add("container file", record.get("id"), Owner(provider, parent=cid))
    elif data.get("status") == "expired" and cid:
        affinity.discard("container", cid)
    else:
        affinity.add("container", data.get("id"), owner)

<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# AutoLLM Router

AutoLLM exposes one model, `auto`, through Chat Completions and Responses.
An administrator supplies named configurations. The proxy checks technical
compatibility and resource ownership, then asks [OpenAI Decisions](https://developers.openai.com/api/docs/guides/decisions)
to select **one eligible name**. Clients receive the provider's native JSON or
SSE stream, including the actual model identifier.

See [the specification](docs/AutoLLM-SPEC-v1.5.md), [architecture](docs/architecture.md)
and [validation report](docs/validation.md) for scope, measurements and limitations.

## Start locally

Install [uv](https://docs.astral.sh/uv/) and use Python 3.13 or later.
From the repository root, create the files once. The commands preserve existing files.

```sh
uv sync --locked
test -f autollm.yaml || cp autollm.example.yaml autollm.yaml
test -f .env || cp .env.example .env
```

Set `OPENAI_API_KEY` and a separate `AUTOLLM_API_KEY` in `.env`.
Generate the latter with `openssl rand -hex 32`. Only trusted server-side
clients should receive it. Environment variables take precedence over the
local `.env`. Keep both files out of version control.

```sh
uv run uvicorn autollm_router.main:app --host 0.0.0.0 --port 8000
```

Bind to `127.0.0.1` on an untrusted network. The default configuration path
is `./autollm.yaml`. Set `AUTOLLM_CONFIG` to select a different file. Restart
after changing configuration, credentials or the catalog.

### Docker

With the same two files in place, run `docker compose up --build`. Compose
binds port 8000 to localhost. The service runs as UID 10001 with a read-only
root filesystem. Make the mounted YAML readable by that user. The image contains
the Python package, routing template, catalog and license. Secrets stay outside
the build context.

```sh
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/ready
```

Both checks are local. Readiness confirms successful startup without verifying
upstream credentials or spending quota.

## Client requests

The examples assume the service key is exported in the client shell. All
`/v1` routes and `/metrics` require it. Generation and routing can incur charges.

```sh
base=http://127.0.0.1:8000/v1
auth="Authorization: Bearer $AUTOLLM_API_KEY"
curl -fsS -H "$auth" "$base/models"

curl -fsS -H "$auth" "$base/chat/completions" --json '{
  "model":"auto","messages":[{"role":"user","content":"Explain UTC."}]
}'

curl -fsSN -H "$auth" "$base/responses" --json '{
  "model":"auto","input":"Explain UTC.","stream":true,"store":false
}'

curl -fsS -H "$auth" "$base/route" --json '{
  "model":"auto","input":"Explain UTC."
}'
```

Use the same `base_url` and service key with the OpenAI SDK. The diagnostic
`POST /v1/route` takes a generation body. It infers Chat Completions from
`messages` and Responses otherwise. It returns `configuration`, `eligible`,
`confidence` and `fallbacks` without generating an answer. It may call Decisions.

* Only the configured virtual model is listed and accepted. The upstream
  payload changes only `model` and `reasoning_effort` (Chat) or
  `reasoning.effort` (Responses). Absent or null configured effort removes
  the client's effort. The string `none` is an explicit API value. Other
  reasoning fields, tools, schema, attachments, unknown fields and `store`
  remain intact.
* SSE and binary bodies stream with backpressure. The proxy decodes HTTP
  compression, filters transport and credential headers, and recalculates
  buffered response lengths. It preserves native errors and masks configured
  keys echoed in HTTP error bodies. Include `"stream_options":{"include_usage":true}`
  yourself for Chat streaming usage.
* For stored Responses, use `GET` or `DELETE /v1/responses/{id}` and
  `POST /v1/responses/{id}/cancel`. Files and Containers operations are listed
  in [the route allowlist](src/autollm_router/resources.py). There are no global
  resource listings. Realtime, audio/video, Batch and fine-tuning are outside scope.

## Configure routing

A minimal four-key configuration runs without descriptions, optional settings,
an external catalog or a custom prompt file.

```yaml
providers:
  hosted: {base_url: https://api.openai.com/v1, api_key_env: OPENAI_API_KEY}
decision_model: {provider: hosted, model: gpt-6-luna}
models:
  first: {provider: hosted, model: gpt-6-luna}
fallback: [first]
```

Use [autollm.example.yaml](autollm.example.yaml) for three OpenAI candidates.
For a mix of a local Chat server and a hosted provider, use the following
pattern or [the LibreChat example](integrations/librechat/autollm.mixed.yaml).

```yaml
providers:
  hosted: {base_url: https://api.openai.com/v1, api_key_env: OPENAI_API_KEY}
  private: {base_url: http://vllm:8000/v1}
decision_model: {provider: hosted, model: gpt-6-luna}
models:
  local:
    provider: private
    model: my-local-model
    description: Use for short text tasks on the private server.
  general: {provider: hosted, model: gpt-6.2-sol, reasoning_effort: medium}
  deep: {provider: hosted, model: gpt-6.2-sol, reasoning_effort: high}
fallback: [general, local]
```

Provider names identify accounts. Include the API path in each base URL.
Omit `api_key_env` for an unauthenticated provider. Every configured key
reference must resolve. Use TLS for remote providers. Reserve HTTP for
controlled local networks with no real upstream secrets. The decision
provider must actually implement `POST /decisions`.

There are three optional top-level keys.

| Key | Default | Effect |
| --- | --- | --- |
| `model_name` | `auto` | Single public model identifier |
| `prometheus` | `true` | Enables collectors and authenticated `/metrics`. Set to `false` to disable both |
| `custom_prompt` | Cost/quality policy below | Instructions appended to the fixed security and selection template |

Omit `custom_prompt` to use “Prefer the most cost-effective configuration without
significantly compromising response quality.” To replace that policy completely,
set `custom_prompt: "Prefer high accuracy for mathematical proofs."`. For no
additional policy set `custom_prompt: ""`. Whitespace-only also removes it.
Null is invalid. Braces remain literal.

Names are internal and have no built-in rank. The [template](src/autollm_router/router_prompt.txt)
sees eligible names and their configured provider, model, optional fixed effort
and optional description in YAML order. Candidate prices stay in the catalog.
The [choice contract](https://developers.openai.com/api/reference/resources/decisions/methods/create)
allows 2–255 options. One eligible candidate bypasses Decisions, and zero gives
HTTP 400. A fresh multi-candidate request gets at most one decision.
Confidence has no effect on selection.

Decision timeouts, invalid answers and inaccessible evidence use the first
eligible named fallback. For generation, only a connection failure before
sending or an HTTP 429 can trigger one eligible alternative. Ambiguous errors,
refusals, authenticated resource operations and started streams are never
replayed. A disconnect cancels upstream work. Providers may still bill it.

### Technical catalog

[model_catalog.yaml](src/autollm_router/model_catalog.yaml) contains capabilities
and USD rates dated 2026-12-13, keyed by normalized base URL and exact model ID.
Review the linked [model documentation](https://developers.openai.com/api/docs/models)
and [pricing](https://developers.openai.com/api/docs/pricing) before deployment.
A new provider or model defaults to ordinary Chat text with unknown pricing.
Advanced capabilities require a verified declaration. Unknown request fields
are left to the upstream. The context check conservatively budgets one token
per UTF-8 byte of visible text and tool/schema definitions plus requested output.
Images, opaque files and remote state require provider-side validation.

To customize, copy the entire packaged catalog, add a destination under
`destinations`, and set `AUTOLLM_CATALOG=/path/to/catalog.yaml`. With Compose,
mount the file read-only at that path and set the variable in the container.
The file replaces the bundled catalog in full. For example, after confirming
your server supports both endpoints and functions, add this mapping.

```yaml
  http://vllm:8000/v1:
    models:
      my-local-model:
        endpoints: [chat/completions, responses]
        features: [function]
        context: 32768
        max_output: 4096
```

Only declare verified destination-level `operations` such as `files`,
`containers` and stored `responses`. Use `responses_features` for Responses-only
features. Code Interpreter requires explicit `code_interpreter` support and
`containers` operations. The optional catalog field `code_interpreter_efforts`
further restricts eligible efforts. Missing prices mean unknown cost. A declared
zero rate excludes local hardware costs.

## Hosted Python and files

[OpenAI Code Interpreter](https://developers.openai.com/api/docs/guides/tools-code-interpreter)
runs at the provider. The client explicitly requests the tool through Responses.
The proxy never executes code or adds tools. Uploads without a model use the
first compatible fallback provider or the sole capable provider. In the mixed
example, `general` places uploads on the hosted account. Referenced files constrain
future operations to their owner.

The following shell example uses `jq`, the exported service key and the
`base` and `auth` variables above. It can incur token and container charges.

```sh
fid=$(printf 'x,y\n1,8\n2,12\n' | curl -fsS -H "$auth" "$base/files" \
  -F purpose=user_data -F 'file=@-;filename=points.csv;type=text/csv' | jq -er .id)

result=$(jq -n --arg f "$fid" '{
  model:"auto",input:"Use Python to plot the CSV and link to chart.png.",
  store:false,tool_choice:{type:"code_interpreter"},
  tools:[{type:"code_interpreter",container:{type:"auto",file_ids:[$f]}}]
}' | curl -fsS -H "$auth" "$base/responses" --json @-)

citation=$(printf '%s' "$result" | jq -ec 'first(.output[].content[]?.annotations[]?
  | select(.type=="container_file_citation"))')
cid=$(printf '%s' "$citation" | jq -er .container_id)
file=$(printf '%s' "$citation" | jq -er .file_id)
curl -fsS -H "$auth" "$base/containers/$cid/files/$file/content" -o chart.png
```

For an explicit container, create it once and pass its ID as a string.
Skip the creation command and retain the previous `cid` to reuse the automatic
container instead. The following call streams the provider's native events.

```sh
cid=$(jq -n --arg f "$fid" '{name:"csv-analysis",file_ids:[$f],memory_limit:"1g"}' \
  | curl -fsS -H "$auth" "$base/containers" --json @- | jq -er .id)
jq -n --arg c "$cid" '{
  model:"auto",stream:true,store:false,input:"Use Python to sum column y.",
  tools:[{type:"code_interpreter",container:$c}]
}' | curl -fsSN -H "$auth" "$base/responses" --json @-
curl -fsS -H "$auth" "$base/containers/$cid/files?limit=10"
```

You can also add a file with `POST /v1/containers/{id}/files` using multipart
`file` or JSON `{"file_id":"..."}`. Delete each disposable container and input
file with `DELETE /v1/containers/{id}` and `DELETE /v1/files/{id}`. Download
outputs promptly. OpenAI documents [20 minutes of inactivity by default](https://developers.openai.com/api/docs/guides/tools-code-interpreter#expiration).
Actual provider status and expiry configuration govern. AutoLLM never keeps
containers alive, restores them or migrates files.

## LibreChat

Follow the [versioned integration guide](integrations/librechat/README.md) for
Docker networking, Chat and Responses presets, attachments, RAG and the native
tool workflow. Use the EPTM-specific Python preset only with a build that
implements it. The standard LibreChat code environment is separate. If you
change `model_name`, update both preset models and the custom endpoint's model list.
Verify client quota enforcement and real-model billing independently before
production use.

## Operational boundaries

* Run one worker and one replica behind a trusted server or TLS reverse proxy.
  One bearer token is one service trust boundary. All its holders share access
  to observed resources. The client must authenticate users and enforce access
  controls. Disable proxy buffering for streaming and prevent request bodies,
  tokens and signed URLs from entering infrastructure logs.
* The proxy stores no conversation, documents or responses. It retains up to
  50,000 technical ownership records for 24 hours, plus bounded session billing
  metadata. Missing, conflicting or expired ownership fails closed. Always use
  the same instance for uploads, subsequent requests, tool loops and downloads.
  Pre-existing external IDs, including vector store IDs without a recorded
  owner, cannot be resolved after restart. Inline RAG and self-contained
  histories work without a remote store.
* The decision provider receives separate untrusted evidence, including
  client text and tool descriptions. The projection prioritizes the last user
  turn and is capped at 24,576 UTF-8 bytes (roughly 8,192 tokens). It omits file
  bytes, resource identifiers, image URLs and tool credentials. The generation
  provider receives the complete routed body. Review both providers' processing,
  retention and regional policies. Never put secrets in descriptions or prompts.
* One process admits 100 active operations and 100 queued for up to 10 seconds.
  The next request receives HTTP 429. Two HTTPX pools share a total budget of
  200 connections and 100 keepalives. Decisions have a two-second deadline.
  Generation and resource requests use a 300-second HTTPX inactivity timeout
  per network operation. Set downstream timeouts and provider budgets separately.
* JSON requests are limited to 8 MiB and buffered JSON responses to 16 MiB.
  Multipart uploads stream up to 512 MiB including framing. Binary downloads
  stream without staging. SSE observation skips events over 1 MiB while relaying
  their bytes. IDs seen only in skipped events cannot establish ownership.
* The protected Prometheus endpoint reports traffic, active and queued work,
  latency, time to first observed output delta, errors, cancellations, fallbacks, tokens
  and estimated cost. `autollm_decision_confidence` observes only valid choices
  with finite confidence in [0, 1]. JSON logs include a generated request ID,
  prompt hash, exclusions, selection, timings and usage. They stay enabled when
  metrics are disabled. TTFT excludes SSE comments and role-only events. It
  stays unreported for buffered responses and streams without a recognized delta.
* Accounting distinguishes decision and generation attempts, ordinary input,
  cache reads and writes, and output including reasoning once. Missing usage
  or rates make costs partial. Known explicit container creations are estimated
  once per session ID, up to 10,000 records for 24 hours. Automatic sessions,
  extended use, nonstandard tiers, regions and other tool charges may be
  unobservable. Reconcile against provider invoices.

## Development and release

```sh
uv sync --locked
uv run pre-commit install
uv run pre-commit run --all-files
uv run pytest
uv run python -m tests.load.run
uv build --no-sources
```

Default tests use local mocks. The [load harness](tests/load/README.md) runs
progressive streams on loopback. The [evaluation harness](tests/evaluation/README.md)
compares routing with fixed baselines. Explicitly paid OpenAI checks run with
`uv run pytest -m live tests/live` and a test project key. They upload synthetic
data, use hosted containers and include a 90-second expiry wait.

[GitHub Actions](.github/workflows/ci.yml) runs standard pre-commit hooks, Ruff
lint and format, ty, REUSE, tests on Python 3.13 and 3.14, a synthetic burst,
package builds and a non-root container smoke test. Only a pushed version tag
such as `v0.1.0` publishes the verified image to
`ghcr.io/7a-i-m/autollm-router` under version and commit tags. Confirm package
ownership and repository permissions before release. Host deployment remains
an operator decision.

Licensed under [GPL-3.0-only](LICENSES/GPL-3.0-only.txt). Use SPDX headers for
new source files and [REUSE.toml](REUSE.toml) for files that must stay verbatim.

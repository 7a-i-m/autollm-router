<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# <img src="docs/icon.svg" alt="" width="40" height="40" align="top"> AutoLLM Router

Use `auto` for OpenAI-compatible Chat Completions and Responses. AutoLLM selects
the model, reasoning effort and service tier, then relays the reply with the
actual model ID.

[Quick start](#quick-start) · [Design](docs/architecture.md) ·
[Tests](docs/validation.md) · [Original spec](docs/AutoLLM-SPEC-v1.5.md)

[![AutoLLM filters by capabilities and ownership. One match goes directly to the provider, multiple matches use OpenAI Decisions, and no matches return HTTP 400. Resource requests bypass selection.](docs/routing.svg)](docs/routing.svg)

AutoLLM tracks resource IDs in memory. Follow-up requests for files, containers
and stored responses go back to the account that owns them.

## Quick start

For a fresh setup, copy the example files from the repository root.

```sh
cp autollm.example.yaml autollm.yaml
cp .env.example .env
```

In `.env`, set `OPENAI_API_KEY` and a separate `AUTOLLM_API_KEY` generated with
`openssl rand -hex 32`. Give trusted server clients only `AUTOLLM_API_KEY`.

**Docker** binds to localhost. Make `autollm.yaml` readable by UID 10001.

```sh
docker compose up --build
```

**Local Python** requires [uv](https://docs.astral.sh/uv/) and Python 3.13+.
Use `--host 127.0.0.1` to restrict access to this machine.

```sh
uv sync --locked
uv run uvicorn autollm_router.main:app --host 0.0.0.0 --port 8000
```

Check startup with `curl -fsS http://127.0.0.1:8000/ready`. This makes no
upstream calls. Set `AUTOLLM_CONFIG` to load a file other than `./autollm.yaml`.
Restart after changing configuration, credentials or the catalog.

## Send a request

Set your client's base URL to `http://127.0.0.1:8000/v1`, API key to
`AUTOLLM_API_KEY` from `.env`, and model to `auto`. For curl, export the key
in your shell. Routing and generation can incur charges.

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
```

Send either body to `POST /v1/route` to inspect eligible configurations, the
choice, confidence and fallbacks without generating an answer. For streaming
Chat usage, include `"stream_options":{"include_usage":true}`.

## Configure routing

Clients request `auto`. Each entry under `models` in `autollm.yaml` is a
candidate. **Every candidate requires a nonblank `description`**, even if
there is only one. You can list the same model with different efforts or tiers.

```yaml
providers:
  openai: {base_url: https://api.openai.com/v1, api_key_env: OPENAI_API_KEY}
decision_model: {provider: openai, model: gpt-6-luna}
models:
  quick:
    provider: openai
    model: gpt-6-luna
    reasoning_effort: none
    service_tier: fast
    description: Extract a stated fact or rephrase a short passage.
  reasoned:
    provider: openai
    model: gpt-6-luna
    reasoning_effort: low
    description: Compare conflicting figures or calculate a result across several steps.
fallback: [reasoned, quick]
```

**AutoLLM ignores client-supplied effort and service tier.** Set
`reasoning_effort` and `service_tier` per candidate. Omit either field or set
it to `null` to use the provider default. An effort of `none` explicitly turns
reasoning off.

Service tiers affect latency and price. The [catalog](src/autollm_router/model_catalog.yaml)
lists known exceptions under `unsupported_tiers`. For example, Luna supports
`fast` and `flex`. Configuring [`ultrafast`](https://developers.openai.com/api/docs/guides/ultrafast-mode)
for Luna stops the router at startup.

See the annotated [OpenAI](autollm.example.yaml) and
[OpenAI + local Chat](autollm.mixed.example.yaml) examples. Each provider
identifies an account. Include the API path in its URL, use HTTPS for remote
servers and omit `api_key_env` for an unauthenticated local server.

### How a request is routed

1. **Filter.** AutoLLM checks the endpoint, tools, input types, context limits
   and ownership of referenced resources. Zero matches return HTTP 400.
   One match goes straight to generation.
2. **Choose.** With several matches, AutoLLM makes one paid
   [Decisions](https://developers.openai.com/api/docs/guides/decisions) call
   to `POST /decisions`. The `decision_model` compares the task with the
   descriptions and your routing policy, then returns one eligible name.
   Confidence is diagnostic only.
3. **Generate.** AutoLLM applies the chosen candidate's model, effort and tier
   and sends the rest of the request unchanged to its provider.

If task text is missing, Decisions times out or the choice is invalid, AutoLLM
uses the first eligible entry in `fallback`. An explicit refusal stops the
request. Generation can retry once on a connection failure before sending or
an HTTP 429. A retry uses the fallback's own settings. Streams are never replayed.

### Write descriptions that distinguish the choices

Describe the task and what makes it hard. In the example, “What total is
printed on this invoice?” fits `quick`. “Recalculate the total after discounts
and tax” fits `reasoned`. Names and YAML order carry no built-in ranking.

The [routing prompt](src/autollm_router/router_prompt.txt) starts with fixed
selection rules. AutoLLM then lists eligible entries in YAML order, including
the effort and tier when set. Here is the entry for `quick`.

```text
- quick:
  Provider: openai
  Model: gpt-6-luna
  Reasoning effort: none
  Service tier: fast
  Description: Extract a stated fact or rephrase a short passage.
```

AutoLLM uses your wording. Shared preferences in `custom_prompt` come last.
The latest user message, recent history, tool details and attachment types go
in a separate `input` field. Routing instructions never enter the generation prompt.

### Optional settings

- `model_name: auto` sets the name clients request.
- `prometheus: true` enables metrics collection and `/metrics`.
- Omit `custom_prompt` for the default policy, “Prefer the most cost-effective
  configuration without significantly compromising response quality.”
  Replace it with `custom_prompt: "Prefer accuracy for proofs."` or clear it
  with `custom_prompt: ""`.

### When a model is missing from the catalog

AutoLLM looks up each candidate by provider `base_url` and exact `model` ID in
the [catalog](src/autollm_router/model_catalog.yaml). **The router still starts
if the pair is missing.** That candidate qualifies only for plain text
`/v1/chat/completions`. The provider checks token limits, effort and tier.

For example, in the [mixed configuration](autollm.mixed.example.yaml), even
a text-only `/v1/responses` request goes to `remote`. AutoLLM also excludes
`text` for tools, images, files and structured output. These checks apply
regardless of the description or `fallback` order. If no candidate
qualifies, AutoLLM returns HTTP 400 before contacting a provider.

### Add a local model

To enable verified features, copy the bundled catalog (dated 2026-12-13)
and add the matching URL and model ID under `destinations`.

```yaml
  http://vllm:8000/v1:
    models:
      my-local-model:
        endpoints: [chat/completions, responses]
        features: [function]
        context: 32768
        max_output: 4096
```

Set `AUTOLLM_CATALOG` to the full replacement file's path. In Docker, mount it
read-only at that path. If upgrading a custom catalog, remove `container_prices`
from destinations and `generation` and `decision` pricing blocks from models.

Verify [capabilities](https://developers.openai.com/api/docs/models) before deployment.
Context checks budget one token per UTF-8 byte of visible text and tool schemas,
plus requested output. Providers validate images, opaque files and remote state.

## Code Interpreter

OpenAI runs Python when the client requests it through Responses. **Tokens and
containers can cost money.** Uploads go to the first compatible fallback
(`remote` in the mixed example) or the sole compatible provider. Files stay
with that account.

Use `jq` and the [client variables above](#send-a-request) to upload a CSV,
start an automatic container and download the chart.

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

Reuse the same container on the next turn.

```sh
jq -n --arg c "$cid" '{
  model:"auto",stream:true,store:false,input:"Use Python to sum column y.",
  tools:[{type:"code_interpreter",container:$c}]
}' | curl -fsSN -H "$auth" "$base/responses" --json @-
```

To create a separate container, run this command and repeat the request
above with `$newcid` in place of `$cid`.

```sh
newcid=$(jq -n --arg f "$fid" '{name:"csv-analysis",file_ids:[$f],memory_limit:"1g"}' \
  | curl -fsS -H "$auth" "$base/containers" --json @- | jq -er .id)
```

Save outputs before [expiry](https://developers.openai.com/api/docs/guides/tools-code-interpreter#expiration)
(default 20 minutes idle). AutoLLM cannot restore expired sessions. Clean up
with `DELETE /v1/containers/{id}` for each container and `DELETE /v1/files/{id}`.

## Operations

**Run one worker and one replica.** The service key protects `/v1` and `/metrics`
and grants access to all observed resources. Enforce user permissions and
quotas in the client. Keep tenants isolated.

| Limit | Behavior |
| --- | --- |
| Admission | 100 active, 100 queued for up to 10 seconds, then HTTP 429 |
| Timeouts | 2 seconds for Decisions, 300 seconds of inactivity per upstream network operation |
| Bodies | 8 MiB JSON request, 16 MiB buffered response, 512 MiB multipart upload |
| Streaming | Events over 1 MiB pass through without recording usage or resource IDs |
| Ownership | 50,000 IDs for up to 24 hours in memory. Restart clears all IDs |

Use TLS across trust boundaries. Disable proxy buffering and sensitive request
logging. AutoLLM stores no conversations. Decisions can receive up to 24,576
bytes of evidence, including user messages and tool descriptions. The generation
provider receives the full routed request. Check both providers' retention policies.

JSON logs and Prometheus report routing, timings, errors and token counts
for Decisions and generation separately. AutoLLM flags missing usage.
Check your provider's billing dashboard for charges.

## Development

```sh
uv run pre-commit install
uv run pre-commit run --all-files
uv run pytest
uv build --no-sources
```

[CI](.github/workflows/ci.yml) runs QA, offline tests, a [load test](tests/load/README.md)
and a container smoke test. Pushing a `vX.Y.Z` tag publishes the tested image to
`ghcr.io/7a-i-m/autollm-router` with version and commit tags.

[GPL-3.0-only](LICENSES/GPL-3.0-only.txt) · [REUSE](REUSE.toml)

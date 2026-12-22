<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# <img src="docs/icon.svg" alt="" width="40" height="40" align="top"> AutoLLM Router

Use `auto` for OpenAI-compatible Chat Completions and Responses. AutoLLM chooses
a model configuration for each request and relays the reply with the actual model ID.

[Quick start](#quick-start) · [Design](docs/architecture.md) ·
[Routing benchmark](docs/benchmark.md) · [Original spec (historical)](docs/AutoLLM-SPEC-v1.5.md)

[![AutoLLM filters by capabilities and ownership. One match goes directly to the provider, multiple matches use OpenAI Decisions, and no matches return HTTP 400. Resource requests bypass selection.](docs/routing.svg)](docs/routing.svg)

AutoLLM tracks resource IDs in memory. Follow-up requests for files, containers
and stored responses go back to the account that owns them.

## Quick start

For a fresh setup, copy the example files from the repository root.
For OpenAI plus a local Chat server, use [the mixed example](#configure-routing)
in place of `autollm.example.yaml`.

```sh
test -e autollm.yaml || cp autollm.example.yaml autollm.yaml
test -e .env || cp .env.example .env
```

These commands keep any existing files. In `.env`, set `OPENAI_API_KEY` and
paste the output of `openssl rand -hex 32` after `AUTOLLM_API_KEY=` without
quotes. Give trusted server clients only `AUTOLLM_API_KEY`.

Start **one** of these servers and leave it running.

**Docker** binds to localhost. Make `autollm.yaml` readable by UID 10001.

```sh
docker compose up --build
```

**Local Python** requires [uv](https://docs.astral.sh/uv/) and Python 3.13+.

```sh
uv sync --locked
uv run uvicorn autollm_router.main:app --host 127.0.0.1 --port 8000
```

### Check the server without provider calls

Open a second terminal in the repository root. Load only the service key.
Keep this terminal open for the examples below, which use curl 7.82+ for `--json`.

```sh
AUTOLLM_API_KEY=$(sed -n 's/^AUTOLLM_API_KEY=//p' .env)
base=http://127.0.0.1:8000/v1
auth="Authorization: Bearer $AUTOLLM_API_KEY"
curl -sS --fail-with-body http://127.0.0.1:8000/ready
curl -sS --fail-with-body -H "$auth" "$base/models"
```

Expect `{"status":"ok"}` and a list containing one model named `auto`.
These check startup and client authentication. Provider credentials and model
access are first tested on an upstream call.

## Send a request

Use any compatible client with base URL `http://127.0.0.1:8000/v1`, the value of
`AUTOLLM_API_KEY` as its API key and `auto` as the model.

**Routing and generation can incur charges.** To inspect a choice without
generating an answer, send a Chat Completions or Responses body to
`POST /v1/route`. This can still send task text to OpenAI for a paid Decisions call.

```sh
curl -sS --fail-with-body -H "$auth" "$base/route" --json '{
  "model":"auto","input":"Explain UTC."
}'
```

`configuration` names the chosen entry from `eligible`. `confidence` can be
`null`, and `fallbacks` lists reasons for using a fallback. A generation
request makes its own selection.

Try Chat Completions for one JSON reply or Responses for a stream of events.

```sh
curl -sS --fail-with-body -H "$auth" "$base/chat/completions" --json '{
  "model":"auto","messages":[{"role":"user","content":"Explain UTC."}]
}'

curl -sSN --fail-with-body -H "$auth" "$base/responses" --json '{
  "model":"auto","input":"Explain UTC.","stream":true,"store":false
}'
```

For streaming Chat usage, include `"stream_options":{"include_usage":true}`.

## Configure routing

`autollm.yaml` requires four sections.

- `providers` names upstream accounts. Include the API path in each URL, use
  HTTPS for remote servers and omit `api_key_env` for a keyless local server.
- `decision_model` is required even for one candidate. Its provider must
  support `POST /decisions` to choose between multiple eligible candidates.
- `models` lists candidates. Each needs a **nonblank `description`**. You can
  list the same model with different efforts or tiers.
- `fallback` is a nonempty ordered list of unique candidate names.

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

Set `service_tier` only if your provider supports it for that model. AutoLLM
forwards the value unchanged. The provider may ignore or reject an unsupported tier.

The [OpenAI example](autollm.example.yaml) uses one account. For
[OpenAI + local Chat](autollm.mixed.example.yaml), copy the mixed example
to `autollm.yaml` and replace the local URL and model ID. Compose starts only
the router. The example hostname `vllm` assumes a server on a shared Docker
network. Even local generation can send task text to OpenAI for selection.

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
   and forwards the request to its provider. With [cost estimates](#response-cost-estimates)
   enabled, the router also reserves `metadata.cost_usd` for Responses.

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

### Routing benchmark

We asked 100 questions twice using a [three-model configuration](tests/evaluation/luna-terra-sol.yaml).
AutoLLM answered **190 of 200** requests correctly. Sol alone answered 198.
Routing took **0.79 seconds longer** on average. On the 199 requests with
complete pricing data, routing cost an estimated **13.9% less** than Sol.
The [benchmark report](docs/benchmark.md) shows which tasks went to Luna,
Terra and Sol and how caching affected savings.

### Optional settings

- `model_name: auto` sets the name clients request.
- `prometheus: true` enables metrics collection and `/metrics`.
- `response_costs: true` adds [USD estimates](#response-cost-estimates) to
  Responses replies. The default is `false`.
- `max_json_mib` limits each incoming JSON body in MiB (default 8, range
  1–512). A 15 MiB inline file uses 20 MiB after base64 encoding. Allow room
  for the rest of the conversation and tools. Larger limits increase peak
  memory use when concurrent requests are buffered.
- `max_sse_event_mib` limits analysis of each incoming server-sent event
  (default 1 MiB, range 1–64). For image generation, set `max_sse_event_mib: 32` at the
  top level of `autollm.yaml`. A final response can repeat an entire base64
  image alongside usage. Size this limit for the largest individual event
  and allow memory for concurrent streams, decoding and re-encoding.
  `max_json_mib` and the 16 MiB non-streaming response limit are independent.
- Omit `custom_prompt` for the default policy, “Prefer the most cost-effective
  configuration without significantly compromising response quality.”
  Replace it with `custom_prompt: "Prefer accuracy for proofs."` or clear it
  with `custom_prompt: ""`.

### Response cost estimates

Set `response_costs: true` at the top level of `autollm.yaml` and restart.
For `POST /v1/responses`, read `metadata.cost_usd` on a JSON reply or
`response.metadata.cost_usd` on a terminal stream event (`response.completed`,
`response.incomplete` or `response.failed`). The value is a decimal string in
USD. For example, a single Luna generation with 23 uncached input tokens and
7 output tokens returns `"0.0000058"` at the bundled standard rates.

AutoLLM removes a client-supplied price before forwarding and preserves the
provider's token counts and other metadata. The estimate includes the selection
call and any generation attempts with reported usage. If any attempt lacks
usable token counts or a required rate, or uses a nonstandard service tier,
the field is absent. The same applies to discounted background completion
windows and priced tools with missing IDs. Treat an absent estimate as unknown.
The router skips provisional results and later polls. An event above
`max_sse_event_mib` passes through unchanged. A skipped terminal event
cannot receive a quote. Check the request log for `oversized_events`.

When a candidate requests `service_tier: auto` or a stream reports `auto`,
AutoLLM waits for the final response to confirm `service_tier: default`
before applying standard rates. A missing or unresolved final tier leaves
the estimate absent. A nonstandard tier such as `priority` at any point
also prevents a standard quote.

To change rates, [load a custom catalog](#load-a-different-configuration-or-catalog).
The [bundled catalog](src/autollm_router/model_catalog.yaml) matches each
attempt by provider URL and model ID. Under a model, `generation` and
`decision` list USD per million tokens. Cache reads, 30-minute writes and
12-hour writes use separate rates. Above `long_context_threshold` input
tokens, the `long_*` rates apply to the whole call. Use zero for a free
category. Existing catalogs without rates still work.

Under each destination, `tool_prices` lists USD per completed tool call by
output item type. Each type and ID pair counts once. The bundled rates cover
web and file searches. Estimates exclude other fees such as container time,
storage and regional premiums. Check the provider's invoice for actual charges.

For image generation, specify the model on the native `image_generation`
tool. The router looks it up under the provider's `image_prices` and prices
`tool_usage.image_gen` once per response, even when multiple calls or copies
of the image appear in the output. The aggregate is separate from the main
model's `usage`. For example, 114 uncached text input tokens and 5,488 image
output tokens on `gpt-image-2.6-flare` add USD 0.16521 at the bundled rates.
An explicit fixed `tool_prices.image_generation_call` replaces token pricing
for that destination.

Image rates are USD per million tokens for text and image inputs, their
cached subsets and image output. When the provider omits cache counts the
estimate uses full input rates and the log records
`image_usage_issue: cache_unknown`. A positive cache total with an ambiguous
split, missing usage for a generated image, SVG authoring or an unknown
model rate prevents a token-based image quote. An estimate with missing
cache counts can exceed the actual charge. Aggregates can omit calls with
incomplete usage. When the log records `multiple_image_calls`, compare
the estimate with the provider's billing records.

### When a model is missing from the catalog

AutoLLM looks up each candidate by provider `base_url` and exact `model` ID in
the [catalog](src/autollm_router/model_catalog.yaml). **The router still starts
if the pair is missing.** That candidate qualifies only for plain text
`/v1/chat/completions`. The provider checks token limits and reasoning effort.

For example, in the [mixed configuration](autollm.mixed.example.yaml), even
a text-only `/v1/responses` request goes to `remote`. AutoLLM also excludes
`text` for tools, images, files and structured output. These checks apply
regardless of the description or `fallback` order. If no candidate
qualifies, AutoLLM returns HTTP 400 before contacting a provider.

### Add a local model

To enable verified features, copy the bundled catalog (dated 2026-12-14)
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

If upgrading an older custom catalog, remove `container_prices` from destinations
and `unsupported_tiers` from models.

Verify [capabilities](https://developers.openai.com/api/docs/models) before deployment.
Context checks budget one token per UTF-8 byte of visible text and tool schemas,
plus requested output. Providers validate images, opaque files and remote state.

### Load a different configuration or catalog

**Local Python** reads `AUTOLLM_CONFIG` (default `./autollm.yaml`) and
`AUTOLLM_CATALOG` (a full replacement for the bundled catalog) from the
environment or `.env`. Relative paths start in the directory where you launch
Uvicorn. Restart after edits.

**Docker Compose** passes `.env` variables into the container and mounts only
`./autollm.yaml` at `/app/autollm.yaml` by default. Use in-container paths for
both variables. For example, set `AUTOLLM_CATALOG=/app/catalog.yaml` in `.env`
and add the second mount under `autollm-router` in [compose.yaml](compose.yaml).

```yaml
    volumes:
      - ./autollm.yaml:/app/autollm.yaml:ro
      - ./catalog.yaml:/app/catalog.yaml:ro
```

Make both files readable by UID 10001. Run `docker compose up --force-recreate`
after editing files, mounts or environment variables.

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
| Timeouts | 5 seconds total for Decisions, 300 seconds of inactivity per upstream network operation |
| Bodies | 8 MiB JSON request by default, 16 MiB buffered response, 512 MiB multipart upload |
| Streaming | Events over `max_sse_event_mib` (default 1 MiB) pass through without recording usage or resource IDs |
| Ownership | 50,000 IDs for up to 24 hours in memory. Restart clears all IDs |

Responses can replay a completed function call and its result before a new
user message without pinning the new turn to the previous model. Active
calls, opaque item IDs, encrypted reasoning and provider resources still
require known ownership. After a restart, retrieving a forgotten container
returns HTTP 404 so clients can provision a replacement. Resource creation
passes the client's `Idempotency-Key` to the provider.

Use TLS across trust boundaries. Disable proxy buffering and sensitive request
logging. AutoLLM stores no conversations. Decisions can receive up to 24,576
bytes of evidence, including user messages and tool descriptions. The generation
provider receives the full routed request. Check both providers' retention policies.

JSON logs and Prometheus report routing, timings, errors and token counts
for Decisions and generation separately. AutoLLM flags missing usage.
Check your provider's billing dashboard for charges.

## Development

The original spec records an earlier design. See [the architecture notes](docs/architecture.md)
for the current routing and relay behavior.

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

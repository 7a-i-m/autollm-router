<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# <img src="docs/icon.svg" alt="" width="40" height="40" align="top"> AutoLLM Router

Use `auto` for OpenAI-compatible Chat Completions and Responses. AutoLLM selects
the model and reasoning effort, then relays the reply with the actual model ID.

[Quick start](#quick-start) · [Design](docs/architecture.md) ·
[Tests](docs/validation.md) · [Original spec](docs/AutoLLM-SPEC-v1.5.md)

[![AutoLLM filters by capabilities and ownership. One match goes directly to the provider, multiple matches use OpenAI Decisions, and no matches return HTTP 400. Resource requests bypass selection.](docs/routing.svg)](docs/routing.svg)

AutoLLM tracks resource IDs in memory. Follow-up requests for files, containers
and stored responses go back to the account that owns them.

## Quick start

From the repository root, create any missing files.

```sh
test -f autollm.yaml || cp autollm.example.yaml autollm.yaml
test -f .env || cp .env.example .env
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

For complete configurations, see [OpenAI](autollm.example.yaml) and
[OpenAI + local Chat](autollm.mixed.example.yaml).
The [routing prompt](src/autollm_router/router_prompt.txt) starts with fixed
selection rules, then lists eligible models and their `description` values.
`custom_prompt` comes last. These instructions only guide model selection.

This minimal `autollm.yaml` has one candidate, so it skips
[OpenAI Decisions](https://developers.openai.com/api/docs/guides/decisions).

```yaml
providers:
  openai: {base_url: https://api.openai.com/v1, api_key_env: OPENAI_API_KEY}
decision_model: {provider: openai, model: gpt-6-luna}
models:
  hosted: {provider: openai, model: gpt-6-luna, reasoning_effort: low}
fallback: [hosted]
```

- **Providers** identify accounts. Include the API path in each URL. Use HTTPS
  for remote servers. Omit `api_key_env` for an unauthenticated local server.
  The decision provider must support `POST /decisions`.
- **Models** pair a provider and model ID with an optional fixed effort.
  Use `description` to say which tasks suit each model. Names imply no ranking.
- **Effort** replaces the client's `reasoning_effort` (Chat) or `reasoning.effort`
  (Responses). Omitted or null removes the override. `none` is an explicit API
  value. Only model and effort change.
- **Fallback** lists candidates in order. A timeout or invalid choice triggers
  the first eligible fallback. A refusal stops the request. Generation can
  retry once if the connection fails before sending or the provider returns
  HTTP 429. Streams are never replayed.

### Optional settings

- `model_name: auto` sets the name clients request.
- `prometheus: true` enables metrics collection and `/metrics`.
- Omit `custom_prompt` for the default policy, “Prefer the most cost-effective
  configuration without significantly compromising response quality.”
  Replace it with `custom_prompt: "Prefer accuracy for proofs."` or clear it
  with `custom_prompt: ""`.

### Add a local model

Unknown URL/model pairs support basic text Chat with unknown cost. To enable
verified features, copy the [catalog](src/autollm_router/model_catalog.yaml)
(dated 2026-12-13) and add an entry under `destinations`.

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
read-only at that path. Verify [capabilities](https://developers.openai.com/api/docs/models)
and [prices](https://developers.openai.com/api/docs/pricing) before deployment.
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

JSON logs and Prometheus report routing, timings, errors, usage and estimated
cost. Missing usage, special rates and tool sessions can make estimates
incomplete. Reconcile them with provider invoices.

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

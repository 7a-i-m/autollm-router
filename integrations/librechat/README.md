<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# LibreChat with AutoLLM

Use [librechat.yaml](librechat.yaml) for the Responses and Chat Completions presets.
Both call the same virtual model. Responses is the default and gives the broadest
tool support. For **native OpenAI Code Interpreter** on the tested EPTM build, use
[librechat.eptm.yaml](librechat.eptm.yaml) instead. It adds an opt-in **AutoLLM Python**
preset. Selecting it can start billable OpenAI containers.

The tested build was `eptm/librechat:v0.8.8-v2` (image ID prefix `29890738de90`,
config version `1.3.17`). Its custom OpenAI client maps `preset.code_execution: true`
to the Responses tool `code_interpreter`. In a separate test, LibreChat's **Run Code**
(`executeCode`) sent functions such as `bash_tool` and `read_file` instead. That feature
uses LibreChat's separate execution environment. The native EPTM extension is absent
from the [upstream v0.8.8 OpenAI configuration](https://github.com/LibreChat-AI/LibreChat/blob/v0.8.8/packages/api/src/endpoints/openai/llm.ts).
Native support on other builds remains unverified. Check the exact image deployed.

## Connect two Compose projects

Start with configured installations of [AutoLLM](../../README.md) and
[LibreChat](https://www.librechat.ai/docs/quick_start/custom_endpoints). Keep both
on the same trusted Docker host. Pin the LibreChat API image in your deployment.
Each project keeps its default network. Only the API and router join the shared
internal network. Use TLS when crossing a trust boundary.

1. In the AutoLLM checkout, set up `autollm.yaml` and `.env`. Choose a random
   `AUTOLLM_API_KEY`. Keep all upstream keys exclusively on the router. Create
   the shared network once and start the proxy.

   ```sh
   docker network create --internal autollm-client
   docker compose -f compose.yaml -f integrations/librechat/compose.router.yaml up -d --build
   ```

2. In the LibreChat checkout, copy your chosen YAML to `librechat.yaml` and merge
   [docker-compose.override.yaml](docker-compose.override.yaml) into the override.
   Add the same service token to LibreChat's `.env` using [.env.example](.env.example).
   Include `custom,agents` if you restrict `ENDPOINTS`. Restart the API.

   ```sh
   docker compose -f docker-compose.yml -f docker-compose.override.yaml up -d api
   ```

3. Log in, start a new chat and select **AutoLLM Responses**. Send a synthetic
   prompt. Confirm one successful `responses` request in the router logs. Select
   **AutoLLM Chat Completions** and verify `chat/completions`. Stop a long response
   and confirm cancellation. To test JSON, add `disableStreaming: true` inside the
   selected `preset`, restart the API and open a fresh chat.

The [model specs](https://www.librechat.ai/docs/configuration/librechat_yaml/object_structure/model_specs)
are enforced for this example. Merge existing specs if you also expose manual models.
Change `models.default` and every `preset.model` together if you change `model_name`.
Choose a `maxContextTokens` budget that fits your candidates. The examples set 32,000
and keep generic LibreChat sampling defaults off the wire with `dropParams`.
The file policy allows small images, text, CSV and PDF. Images go to vision-capable
models. Prefer Responses for native PDF attachments. For **File Search**, configure
LibreChat's RAG API and permissions, attach a small text file, then ask the model to
find a word in it. LibreChat calls its RAG service and sends function results through
AutoLLM. This workflow needs no OpenAI vector store routes.

[autollm.mixed.yaml](autollm.mixed.yaml) is a router-side example with OpenAI and
a private OpenAI-compatible text server. Set its URL and model to your own. Ordinary
text chat can use both providers. Responses and uploads use the compatible OpenAI
account. The private server needs verified catalog metadata for advanced features.

## Native Python acceptance check

Use an approved OpenAI account with Files, Containers and Responses access.
For a small, reproducible live check the following router config fixes generation
to one candidate. This avoids a Decisions call. The provider stays first in
`fallback` for uploads. Keep one router process and one shared trust domain.

```yaml
providers:
  openai: {base_url: https://api.openai.com/v1, api_key_env: OPENAI_API_KEY}
decision_model: {provider: openai, model: gpt-6-luna}
models:
  hosted: {provider: openai, model: gpt-6-luna, reasoning_effort: low}
fallback: [hosted]
```

1. With the EPTM YAML active, select **AutoLLM Python** in a new conversation.
   Create a tiny file and attach it using the paperclip.

   ```sh
   printf 'month,sales\nJan,17\nFeb,26\n' > demo.csv
   ```

2. Ask “Use the Python tool to read the attached demo.csv. Assign total sales
   to the variable sample_sum and print it. Save a bar plot to /mnt/data/chart.png
   using matplotlib. Reply only with the sum and a markdown link to chart.png.”
   Confirm the sum is 43. Open the image and save a copy. Verify the PNG signature.
   The EPTM client can explicitly create the container, stage the CSV with
   `POST /v1/containers/{id}/files`, and use the resulting ID in the tool.
   It fetches the cited file from `GET /v1/containers/{id}/files/{file_id}/content`.
   LibreChat stores the downloaded copy subject to its own retention policy.
3. In the same conversation ask “In the same Python session, run
   print(sample_sum + 7) without redefining sample_sum. Return just the number.”
   Expect 50. Check that both turns reference one signed container session in
   LibreChat. Verify only one container creation using a synthetic test fixture
   or the provider dashboard. Avoid logging bearer tokens and request bodies.
4. Save all outputs before [container expiration](https://developers.openai.com/api/docs/guides/tools-code-interpreter).
   To check expiry, let the provider's idle interval elapse without polling.
   Request metadata for the old ID through the authenticated router and verify
   an expired status or the provider's error. The EPTM client can skip reuse
   after 20 minutes or request another container after a 404. It may re-upload
   files and incur another charge. Python variables cannot be assumed to survive.
   AutoLLM never restores state. Remove any test-created resources still active.

## Verification record

On 2026-12-13 a disposable LibreChat instance and synthetic account were used.
The browser connected to the tested image through an isolated local network.

| Scenario | Result |
| --- | --- |
| Real AutoLLM and simulated generation, Decisions and RAG | Both protocol presets streamed text. Two text chat turns each called Decisions. Responses excluded the chat-only provider. CSV text, PNG input, a File Search function loop with retrieved text and source display, cancellation and HTTP 400 rendering passed. The UI displayed preset labels. |
| EPTM native tool with simulated upstream | JSON and SSE sent the native tool and retrieved cited PNG bytes. A synthetic 404 reached LibreChat, which requested a fresh container and re-staged files. |
| Live OpenAI through AutoLLM Python using the config above | Two streamed turns, one container. The UI showed 43, loaded a 900 × 600 image with verified PNG bytes, then returned 50. Both stored Responses and the test container were deleted with HTTP 200. |
| Unverified | Natural live expiry, live non-streamed native execution through this UI, a real RAG index, a live second provider, and production quotas. CI-10 remains open for live expiry. |

With `titleConvo: false`, a background LibreChat title lookup occasionally
returned 404 within LibreChat. It did not interrupt generation. The live test
used a temporary network, a private database and a simulated LibreChat text
extraction service. Only the proxy had upstream credentials.

For a repeatable **offline** check of schema parsing and actual LibreChat client
serialization, run the following from this directory with the image already
available. [verify.cjs](verify.cjs) intercepts the HTTP client in memory and
checks the selected API, authorization, virtual model and tools. It exercises
neither the browser nor provider execution.

```sh
for file in librechat.yaml librechat.eptm.yaml; do
  docker run --rm -i --network none --entrypoint node \
    -v "$PWD/$file:/app/librechat.yaml:ro" -e AUTOLLM_API_KEY=synthetic \
    eptm/librechat:v0.8.8-v2 - < verify.cjs
done
```

## Billing, isolation and production checks

[LibreChat's tokenConfig](https://www.librechat.ai/docs/configuration/librechat_yaml/object_structure/custom_endpoint#tokenconfig)
sets static rates per model. A single rate for `auto` cannot match all selected
providers, Decisions charges, cache prices and tool sessions. These examples
leave it unset. AutoLLM relays the real model and usage. In the observed streaming
Chat requests LibreChat omitted `stream_options.include_usage`, so usage may be
missing. Never interpret missing counts as free usage.

Before enforcing quotas, compare test-user balances and transaction records
with proxy usage and provider statements across models, cached turns, tools and
cancellation. Test a limit crossing and confirm access is denied as required.
Block production if required EPTM quotas are unverified or ineffective. All
users of the service token share a provider trust boundary. Restrict it to the
server, enforce user access in LibreChat and keep independent tenants separate.

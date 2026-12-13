<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# LibreChat with AutoLLM

[librechat.yaml](librechat.yaml) provides **AutoLLM Responses** (default) and
**AutoLLM Chat Completions**. Both use the same model, `auto`.

## Connect with Docker Compose

Run both projects on the same trusted host. Keep upstream keys on the router.

1. In AutoLLM, [prepare `.env` and `autollm.yaml`](../../README.md#quick-start).
   Create the shared network once and start the router.

   ```sh
   docker network create --internal autollm-client
   docker compose -f compose.yaml -f integrations/librechat/compose.router.yaml up -d --build
   ```

2. In LibreChat, copy or merge [librechat.yaml](librechat.yaml) and
   [docker-compose.override.yaml](docker-compose.override.yaml). Set the same
   `AUTOLLM_API_KEY` in [`.env`](.env.example). If you restrict `ENDPOINTS`,
   include `custom,agents`. Restart the API.

   ```sh
   docker compose -f docker-compose.yml -f docker-compose.override.yaml up -d api
   ```

3. Send a message in a new chat with each preset. Check the router logs for
   `responses` and `chat/completions`. For JSON, add `disableStreaming: true`
   to the preset, restart the API and open a new chat.

## Adjust the presets

- If you renamed `auto`, update `&model` once. Set `maxContextTokens` in
  `&responses` to fit your models. With `modelSpecs.enforce: true`, list any
  manual models you want to keep.
- [OpenAI + local Chat](autollm.mixed.yaml) is a router config. Set the local
  URL and model ID. Only Chat text can use the local server by default.
- Use Responses for PDFs. File Search requires LibreChat's RAG service and
  permissions. LibreChat sends the retrieved text through AutoLLM.

## Test OpenAI Code Interpreter

**Billable.** Tested on `eptm/librechat:v0.8.8-v2`. Its `code_execution` preset
requests OpenAI's native tool. LibreChat's **Run Code** uses a separate service.
[Upstream v0.8.8](https://github.com/LibreChat-AI/LibreChat/blob/v0.8.8/packages/api/src/endpoints/openai/llm.ts)
lacks the EPTM extension.

1. Use the [minimal router config](../../README.md#configure-routing) with
   OpenAI Files, Containers and Responses access. Uncomment the `autollm-python`
   preset in `librechat.yaml`, restart the API and select **AutoLLM Python**.
2. Run `printf 'month,sales\nJan,17\nFeb,26\n' > demo.csv` and attach the file.
   Ask “Use Python to sum sales in demo.csv. Save the total as `sample_sum`
   and print it. Make a bar chart and link to `/mnt/data/chart.png`.”
   Expect **43**. Open and download the PNG.
3. In the same chat ask “Run `print(sample_sum + 7)` without redefining
   `sample_sum`.” Expect **50**. Confirm a single container in the provider dashboard.
4. Save outputs, then leave the session idle until expiry. Check the old ID via
   `GET /v1/containers/{id}` for an expired status or error. LibreChat may create
   another billable container and re-upload files. Delete remaining test resources.

To check the presets **offline**, run from this directory with the image installed.

```sh
docker run --rm -i --network none --entrypoint node \
  -v "$PWD/librechat.yaml:/app/librechat.yaml:ro" -e AUTOLLM_API_KEY=synthetic \
  eptm/librechat:v0.8.8-v2 - < verify.cjs
```

## Before production

Enforce user access in LibreChat. A static rate for `auto` cannot capture model,
cache, routing and tool costs. Streaming Chat can omit usage. Compare balances
with provider charges and test that exceeding a quota blocks access. **Keep
production blocked until required quotas work.** See [verified scenarios and
gaps](../../docs/validation.md#librechat).

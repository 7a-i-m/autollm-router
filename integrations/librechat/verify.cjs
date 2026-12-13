// SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
// SPDX-License-Identifier: GPL-3.0-only

// Run inside the LibreChat image with --network none. Use only synthetic data.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { load } = require('js-yaml');
const { configSchema } = require('librechat-data-provider');
const { initializeCustom } = require('@librechat/api');
const { initializeModel, Providers } = require('@librechat/agents');

const appConfig = configSchema.parse(load(readFileSync('/app/librechat.yaml', 'utf8')));
const specs = appConfig.modelSpecs.list;
const models = appConfig.endpoints.custom[0].models.default;

async function check(spec) {
  const { endpoint, model, useResponsesApi, code_execution } = spec.preset;
  const responses = spec.name !== 'autollm-chat';
  const native = spec.name === 'autollm-python';
  assert.equal(useResponsesApi, responses);
  assert.deepEqual(models, [model]);
  assert.ok(spec.preset.maxContextTokens > 0);
  const { llmConfig, configOptions, tools } = await initializeCustom({
    endpoint,
    model_parameters: { model, useResponsesApi, code_execution, temperature: 0.5 },
    runtime: { appConfig, user: { id: 'synthetic' }, requestBody: {} },
    db: {},
  });

  if (native) {
    assert.equal(code_execution, true);
    assert.deepEqual(tools, [{ type: 'code_interpreter', container: { type: 'auto' } }]);
  }
  const path = responses ? 'responses' : 'chat/completions';
  let calls = 0;
  async function fetch(url, init) {
    calls++;
    assert.equal(String(url), 'http://autollm-router:8000/v1/' + path);
    assert.equal(new Headers(init.headers).get('authorization'), 'Bearer synthetic');
    const body = JSON.parse(init.body);
    assert.equal(body.model, model);
    assert.ok(responses ? body.input : body.messages);
    assert.equal(body.temperature, undefined);
    assert.equal(body.tools.length, 1);
    assert.equal(body.tools[0].type, native ? 'code_interpreter' : 'function');
    const text = 'Synthetic response';
    const message = { type: 'message', role: 'assistant', id: 'msg_test' };
    return Response.json(responses ? {
      id: 'resp_test', object: 'response', model: 'fixture', status: 'completed',
      output: [{
        ...message, status: 'completed',
        content: [{ type: 'output_text', text, annotations: [] }],
      }],
    } : {
      id: 'chatcmpl-test', object: 'chat.completion', model: 'fixture',
      choices: [{ index: 0, message: { role: 'assistant', content: text }, finish_reason: 'stop' }],
    });
  }

  const client = initializeModel({
    provider: Providers.OPENAI,
    clientOptions: {
      ...llmConfig,
      streaming: false,
      maxRetries: 0,
      configuration: { ...configOptions, fetch },
    },
    tools: native ? tools : [{
      type: 'function',
      function: { name: 'ping', description: 'Ping', parameters: { type: 'object', properties: {} } },
    }],
  });
  const output = await client.invoke('Hello');
  assert.equal(calls, 1);
  assert.match(JSON.stringify(output.content), /Synthetic response/);
  console.log('Verified ' + spec.name + ' with synthetic /v1/' + path);
}

async function main() {
  const names = specs.map(spec => spec.name);
  assert.ok(names.includes('autollm-responses') && names.includes('autollm-chat'));
  assert.ok(appConfig.fileConfig.endpoints.AutoLLM.supportedMimeTypes.includes('^image/(png|jpeg|webp)$'));
  assert.ok(appConfig.endpoints.agents.capabilities.includes('tools'));
  for (const spec of specs) await check(spec);
}

main().then(() => process.exit(0)).catch((err) => {
  console.error(err);
  process.exit(1);
});

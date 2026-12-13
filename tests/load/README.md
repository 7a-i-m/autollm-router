<!--
SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
SPDX-License-Identifier: GPL-3.0-only
-->

# Synthetic load tests

Run from the repository root on Linux with the locked development environment. The
runner launches a single Uvicorn proxy process and two independent loopback
simulators on temporary ports. It generates its own local token, configuration
and catalog. Both upstreams support the synthetic workload. The first serves
Decisions and chooses the destination encoded in the synthetic prompt. Each
upstream rejects requests intended for the other. The second responds twice as
slowly as the first. Neither simulator executes code or connects to a live API.

## Burst and recovery

```sh
uv run python -m tests.load.run
```

Ten batches start 50 calls together. Each upstream pauses after its first
events until all clients have received data. The first batch runs 50 Responses
streams with Code Interpreter events and downloads 50 cited files, one per
open stream. Each download must also deliver part of the file before any stream
can finish. Later batches mix Responses and Chat Completions. The runner checks
the destination, event sequence, terminal data, and unique per-request markers.
It also tests a refusal, an in-stream error and a client disconnect, then checks
that active and waiting gauges recover while the cancelled upstream is stalled.

The JSON report gives nearest-rank P50/P95/P99 for time to first data event
and total client duration in milliseconds. The deliberate barrier contributes
to total duration. These measurements include local networking and simulation. A separate JSON
report gives proxy-side wait, filtering, decision, total routing, TTFT and
upstream percentiles for up to the last 10,000 successful HTTP generation
requests marked successful by the proxy. The runner also groups all requests
by endpoint, HTTP status, outcome and fallback causes. For example, a decision
timeout may trigger a fallback to the first provider. If the synthetic marker
targets the second provider, the simulator deliberately returns HTTP 400. Check
`proxy_outcomes_by_fallback` for the cause. The client validation counts
malformed or incomplete streams as failures during sustained runs.

## Sustained runs with Locust

```sh
uv run python -m tests.load.run --users 50  --duration 15m --csv /tmp/nominal
uv run python -m tests.load.run --users 100 --duration 15m --csv /tmp/target
uv run python -m tests.load.run --users 200 --duration 5m --delay 12 --csv /tmp/overload
uv run python -m tests.load.run --users 50  --duration 8h --csv /tmp/endurance
```

Users start at the requested count per second and send another request as soon
as the previous stream is fully consumed. This is a closed-loop workload, so
the count of in-flight requests can dip between calls. Locust reads the entire
small simulated stream into the client to measure end-to-end latency. It reports
HTTP errors, invalid responses, throughput and latency percentiles separately
for each API. The CSV history captures changes over time. The runner reports
proxy CPU percentiles (100% represents one core) and resident memory at startup,
sampled peak and shutdown. Locust runs sample every second. Bursts use only the
start and end samples and one average CPU measurement. Repeat on an isolated
host with separate resources for the load generator and simulators before
drawing sizing conclusions.

For overload, the 12 and 24 second upstream delays exceed the queue's ten
second wait limit. Expect some HTTP 429 failures and a nonzero Locust status.
Inspect the failure summary for unexpected errors. After an overload, verify
a fresh burst also succeeds. For other runs require zero failed responses and
complete event sequences. Check that throughput stabilizes and that memory
plateaus after the bounded affinity cache fills. Start and end RSS alone cannot
prove the absence of leaks.

## Live validation

The load runner deliberately has no live target override. For a separately
approved live test use an isolated deployment with synthetic inputs and a
provider spending limit. Begin with one capped text call, then increase
concurrency in small batches only within approved requests, tokens and spend.
Include Decisions and possible fallback attempts in those budgets. Ask Chat
Completions for streaming usage and consume each stream through completion.
Stop on throttling, errors or the agreed budget. Measure queue, routing, TTFT
and upstream durations from the proxy's protected metrics and logs separately
from the client's total duration. Only run hosted Code Interpreter tests with
an explicit allowance for container sessions. Simulated results establish
neither live quotas nor quality.

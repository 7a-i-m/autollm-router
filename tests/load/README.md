<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# Synthetic load tests

Run from the repo root on Linux. The runner starts one proxy and two simulated
providers on loopback with temporary credentials. It makes no paid calls.

## Burst and recovery

```sh
uv run python -m tests.load.run
```

Ten batches of 50 streams check routing, event order and isolation. The first
batch keeps all 50 Responses streams open until each cited file starts
downloading. Later batches mix both APIs. A refusal, a stream error and a
disconnect test whether the proxy frees all slots.

## Sustained runs with Locust

```sh
uv run python -m tests.load.run --users 50  --duration 15m --csv /tmp/nominal
uv run python -m tests.load.run --users 100 --duration 15m --delay 1 --csv /tmp/target
uv run python -m tests.load.run --users 200 --duration 5m --delay 12 --csv /tmp/overload
uv run python -m tests.load.run --users 50  --duration 8h --csv /tmp/endurance
```

Each user starts a new request after consuming the previous stream. The first
provider takes `--delay` seconds (default 0.5), the second twice as long.
**Overload** exceeds the 10-second queue timeout. Expect HTTP 429 and a nonzero
exit, then rerun the burst. All other runs should have zero failures.

## Reading results

- Locust CSV covers throughput, errors and latency through the last byte.
  Burst JSON reports P50/P95/P99 to first data and completion in milliseconds.
  Total time includes the deliberate wait for all clients.
- `proxy_ms` covers queueing, filtering, decision, routing, first output and
  upstream time for up to the last 10,000 successful generations. For HTTP
  400, check `proxy_outcomes_by_fallback`. Simulators reject misrouted requests.
- With `--csv`, `<prefix>_proxy.csv` records CPU (100% = one core), resident
  memory and open file descriptors every second.
  Look for stable throughput and memory once the cache fills. Bursts report
  average CPU and only start/end memory. Isolate the proxy before sizing it.

For separate live tests, use synthetic data and cap requests, tokens and spend,
including Decisions, retries and any container fees. Start with one text call,
request Chat streaming usage and consume each stream fully. Increase concurrency
gradually. Stop on errors, throttling or budget limits.

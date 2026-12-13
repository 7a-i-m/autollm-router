<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# Validation record · 2026-12-13

The results below come from the implementation checkout on a shared Linux host.
Provider calls used synthetic inputs. No student or staff data was used.

## Reproducible checks

| Check | Result |
| --- | --- |
| `uv sync --locked` and `uv run pre-commit run --all-files` | Passed, including standard hooks, Ruff, ty and REUSE |
| `uv run --isolated --locked --python 3.13 pytest -q` | 124 passed, four paid tests excluded |
| `uv run --isolated --locked --python 3.14 pytest -q` | 124 passed, four paid tests excluded |
| `uv build --no-sources` | Wheel and source distribution built. The wheel includes the YAML catalog, template and GPL license |
| `docker build -t autollm-router:check . && bash tests/container.sh` | Network-disabled, read-only container with four configuration keys passed startup, health, authentication, listing and routing checks as UID 10001 |
| `docker compose up --build --wait` | Disposable project with synthetic credentials and an ephemeral loopback port passed health and model listing. Removed after checking |
| `actionlint .github/workflows/ci.yml` | Passed locally with actionlint 1.7.9. Registry publication requires a release tag |

The [offline suite](../tests/integration) exercises both native APIs through the
OpenAI SDK and raw HTTP, rejection of incompatible choices, request equality,
provider credential isolation, opaque state, tool loops, container ownership,
stream fragmentation, account collisions, usage, safe retries, cancellation
and queue recovery. Admission tests hold 100 active and 100 waiting, reject
the next request, then verify recovery. Other tests block the last chunk of
50 uploads, or run 50 Code Interpreter streams with 50 simultaneous downloads
using references observed before the streams end.

## Live OpenAI checks

Four opt-in tests in [test_openai.py](../tests/live/test_openai.py) passed.
Run `uv run pytest -m live tests/live` only with an approved project and budget.
They were executed in two batches during implementation.

* Luna accepted the predefined `choice` question. The proxy completed a
  diagnostic, a Chat Completions request and a streamed Responses request.
* With Luna at low effort, native Python processed a synthetic CSV in an
  automatic container. The test followed the streamed citation, checked PNG
  bytes, then used the same container in a non-streamed turn.
* Explicit container creation with an uploaded file and listing succeeded.
  With a separate one-minute `expires_after`, a generation request after
  90 seconds of inactivity returned an error as expected.
* The tests deleted their uploaded files and attempted cleanup of every
  returned container. They use `store: false` for generation.

The [EPTM LibreChat verification](../integrations/librechat/README.md#verification-record)
is separate from the API tests. In the browser, the EPTM-specific preset
reached OpenAI, computed a sum from the CSV, displayed the generated PNG and
reused a Python variable on a second turn. The UI expiration test used a
simulated 404. The pinned client has a 20-minute reuse window and no short
expiry override. CI-10 remains open for natural expiry through the live UI.

## Simulated load

[Run commands and methodology](../tests/load/README.md) use two loopback
providers, a single Uvicorn worker and no paid requests. Each provider checks
the synthetic marker in every request. Parallel runs used independent ports
and processes on the same machine. These are closed-loop client counts.
The proxy, simulators, load drivers and other applications shared CPU.
The measurements do not establish performance on the proposed 2 vCPU, 1 GiB
deployment or under live provider quotas.

### Changes prompted by testing

The initial 15-minute 50-user run completed 54,503 requests with eight HTTP
400s and one HTTP 502. During a concurrent 100-user probe, routing P95 exceeded
two seconds and the probe was stopped early. The simulators reject a fallback
to a different destination with HTTP 400. Those first logs did not capture
individual causes, so this explanation is provisional. A separate idle-socket
probe reproduced read and protocol errors around Uvicorn's five-second idle
close. The new HTTPX pools separate Decisions from long-lived generation and
retire idle sockets after four seconds. The load harness now reports fallback
causes by outcome. A subsequent 45-second 100-user probe with 0.5/1 second
upstream delays completed 5,234 requests with zero failures.

### Repeat runs

The 50-user workload uses the default 0.5/1 second upstream delays. The
100-user target uses `--delay 1` (1/2 seconds) to exercise concurrent streams
without maximizing request rate on the shared machine. The overload test
uses `--delay 12` (12/24 seconds) to deliberately exceed the ten-second queue
deadline. Default Locust percentiles cover all completed requests, including
expected refusals. Proxy routing percentiles sample up to the last 10,000
successful generations. RSS is sampled once per second in sustained runs.

| Users × duration | Requests | Errors / fallbacks | Client P50 / P95 / P99 (ms) | Routing P95 (ms) | CPU P95 (one core) | Peak RSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 50 × 15 min | 55,666 | 0 / 0 | 680 / 1,100 / 1,100 | 65.46 | 69% | 95.5 MiB |
| 100 × 15 min | 56,974 | 0 / 0 | 2,000 / 2,100 / 2,200 | 90.05 | 75% | 110.2 MiB |

Both runs finished at their peak sampled RSS. The ownership cache grows as
the workload introduces new IDs. A longer test is required to verify that
memory stabilizes.

The five-minute 200-user run completed 1,732 requests successfully and
returned 2,500 queue refusals (HTTP 429), with no other errors. The proxy's
peak sampled RSS was 94.6 MiB. The overload driver reports an expected nonzero
exit for HTTP 429. The separate admission test verifies recovery within the
same running instance.

After overload, a fresh burst run completed ten batches of 50 concurrent
streams, including 266 Responses with synthetic Code Interpreter events,
234 Chat Completions and 50 concurrent binary downloads. First SSE event
latencies were 278 / 428 / 485 ms at P50 / P95 / P99. Total stream durations
were 486 / 616 / 638 ms. Proxy routing P95 was 288 ms and time to first
recognized output delta P95 was 472 ms. The synthetic refusal, native SSE
error and disconnect were each recorded separately and the slots recovered.
The two 15-minute tests began before the TTFT refinement, so only the later
burst is used for the output-delta measurement.

## Quality and cost smoke test

The [evaluation harness](../tests/evaluation/README.md) ran live on all five
[synthetic smoke cases](../tests/evaluation/smoke.yaml) with
[the example configurations](../autollm.example.yaml). Sol Medium was the
preselected standard. Each objective answer needed an exact match after
trimming surrounding whitespace. The routed arm and all three fixed arms
each scored 5/5. There were five Decisions calls, 20 generations and no
fallbacks. All five decisions selected Luna.

| Arm | Mean latency | Mean estimated USD per case |
| --- | ---: | ---: |
| Direct including decision | 1.19 s | 0.00003320 |
| Fixed Luna none | 0.68 s | 0.00000556 |
| Fixed Sol medium | 1.20 s | 0.00011120 |
| Fixed Astra high | 1.50 s | 0.00068480 |

The catalog-based estimates include reported reasoning tokens. In this small
sample the cheapest acceptable fixed configuration was always Luna. The
routed arm therefore paid extra for decisions compared with fixed Luna.
The observed difference from fixed Sol was 70.1% lower estimated cost
(paired bootstrap interval 66.0–73.0% within these five cases). This narrow
sample cannot establish general savings, quality loss or under-routing rates.
Provider invoices remain authoritative.

## Open before production

* AC-10 endurance at 50 users for eight hours and representative live load
  remain unverified. Check CPU, sustained memory, connection reuse, event
  isolation and provider quotas in the intended environment.
* Validate live UI expiration, required EPTM token quotas, retention and
  account isolation. A simulated RAG backend and a simulated second provider
  were used. An independent live second provider and real index are unverified.
* Run an independent human-reviewed 500–1,000 case evaluation before making
  quality or savings claims. No distributed affinity, multi-tenant isolation,
  production infrastructure deployment or registry release was tested.

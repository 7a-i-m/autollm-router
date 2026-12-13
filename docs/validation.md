<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# Validation · 2026-12-13

All tests used synthetic data. Eight-hour endurance and live load (AC-10),
live LibreChat expiry (CI-10), production quotas and a representative quality
study remain open.

## Local checks

| Check | Result |
| --- | --- |
| [Pre-commit, tests and builds](../README.md#development) | Passed. 124 offline tests on each of Python 3.13 and 3.14. Wheel and source distribution built. |
| `docker build -t autollm-router:check . && bash tests/container.sh` | Passed offline as UID 10001 with a read-only filesystem. |
| `docker compose up --build --wait` | Health and authenticated model listing passed. |
| `actionlint .github/workflows/ci.yml` | Passed locally. Registry publication and production deployment untested. |

## Live OpenAI

All four [API tests](../tests/live/test_openai.py) passed. To rerun, set a test
project key in `.env` and run `uv run pytest -m live tests/live`. **Charges apply.**

- Decisions, route diagnostics, Chat Completions and streamed Responses worked.
- Python read a CSV in an automatic container. The test downloaded the cited PNG
  and reused the container in a non-streamed turn.
- Explicit creation and file listing worked. A container set to expire after
  one idle minute returned the expected error after 90 seconds.

## LibreChat

[Browser checks](../integrations/librechat/README.md) used
`eptm/librechat:v0.8.8-v2` (image `29890738de90`, config `1.3.17`).

| Backend | Observed |
| --- | --- |
| Live OpenAI, simulated text extraction | Two streamed turns reused one Python container. The UI displayed 43, a downloadable 900 × 600 PNG, then 50. Test Responses and container deleted. |
| Simulated generation, Decisions and RAG | Both presets streamed. Text, PNG, CSV, File Search with sources, cancellation and HTTP 400 display passed. |
| Simulated native Python | JSON and streaming retrieved the PNG. A 404 triggered a fresh container and repeat upload. |

Live UI expiry, non-streamed live Python in the UI, a real RAG index and a live
second provider remain unverified. Check [quota enforcement](../integrations/librechat/README.md#before-production),
retention and account isolation before deployment.

## Simulated load

[Reproduce the runs](../tests/load/README.md) with one worker and two loopback
providers. The proxy, simulators and clients shared a Linux host. Both 15-minute
runs had **zero errors and zero fallbacks**.

| Users | Requests | Client P50 / P95 / P99 (ms) | Routing P95 (ms) | CPU P95 (one core) | Peak RSS |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 50 | 55,666 | 680 / 1,100 / 1,100 | 65.46 | 69% | 95.5 MiB |
| 100 | 56,974 | 2,000 / 2,100 / 2,200 | 90.05 | 75% | 110.2 MiB |

- **Overload** at 200 users for five minutes produced 1,732 successes and
  2,500 expected HTTP 429s. No other errors. Peak RSS was 94.6 MiB.
- **Burst** ran 10 batches of 50 streams, including 50 concurrent downloads.
  P95 was 428 ms to first event, 472 ms to first output and 616 ms to completion.
  Slots recovered after a refusal, stream error and disconnect.
- **Memory** peaked at the end of both sustained runs. Verify that it stabilizes
  on the target host. These runs cannot establish live capacity.

An earlier 50-user run had nine errors in 54,503 requests. A concurrent
100-user probe stopped when routing P95 exceeded two seconds. The results
above use separate connection pools and a four-second idle timeout for pooled
connections. The original causes remain uncertain.

## Live quality and cost

All configurations scored **5/5** on the [smoke cases](../tests/evaluation/smoke.yaml).
All five decisions chose Luna. There were 20 generations and no fallbacks.

| Configuration | Mean latency | Estimated USD per case |
| --- | ---: | ---: |
| Routed, including Decisions | 1.19 s | 0.00003320 |
| Luna, none | 0.68 s | 0.00000556 |
| Sol, medium (baseline) | 1.20 s | 0.00011120 |
| Astra, high | 1.50 s | 0.00068480 |

Routing cost an estimated 70.1% less than Sol (paired interval 66.0–73.0%)
but more than fixed Luna. Five cases cannot establish general savings or quality.
Use an [independent evaluation](../tests/evaluation/README.md) of 500–1,000 cases.

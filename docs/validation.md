<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# Validation · 13 December 2026

Tested revision `92a9e20` with synthetic data. All live calls used
[GPT-6 Luna](../tests/lowcost.yaml). Load tests used two loopback simulators.

## Local checks

- [Pre-commit](../.pre-commit-config.yaml), lockfile, wheel, source archive
  and workflow lint passed. All 154 offline tests passed on Python 3.13 and
  3.14, and on 3.13 from the unpacked archive.
- The [container smoke test](../tests/container.sh) passed with a read-only
  filesystem as UID 10001.

## Simulated load

[Run the tests](../tests/load/README.md) with one worker. Clients, simulators
and proxies shared a Linux host. The shorter runs overlapped the endurance run.
Client latency includes the last byte. Routing covers the last 10,000 successes.

| Users | Duration | Requests | Errors | Client P50 / P95 / P99 (ms) | Routing P95 | CPU P95¹ | Peak RSS |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 50 | 15 min | 55,602 | 0 | 1,000 / 1,100 / 1,100 | 65 ms | 68% | 95.4 MiB |
| 100 | 15 min | 56,928 | 0 | 2,000 / 2,100 / 2,200 | 87 ms | 74% | 109.9 MiB |

¹ 100% is one CPU core.

- **Overload** at 200 users for five minutes produced 1,748 successes and
  2,500 expected HTTP 429s. A separate saturation test verified that the same
  worker served 50 more streams after the queue expired.
- **Burst** completed 10 batches of 50 streams and 50 parallel downloads.
  P95 was 402 ms to the first event and 554 ms to completion.
- **Endurance** reached 222,525 requests with no failures in the first hour
  at 50 users. The full eight-hour result is pending.

With 50 paused streams and 56.6 MiB of mixed text and image inputs, retained
Python allocations dropped from 115.2 MiB at `a64b839` to 2.0 MiB. This
separate mock test excluded prebuilt client data. All slots were released.

## Live OpenAI

All four [API tests](../tests/live/test_openai.py) passed, including CSV
processing, PNG download, container reuse and expiry. Run
`uv run pytest -m live tests/live` with a test project key in `.env`. **Charges apply.**

A separate check completed 15 short streams in groups of 1, 2, 4 and 8 with
no errors or fallbacks. Production quotas, 50 live streams and a second live
provider remain unverified.

## Live quality and cost

**Fixed low reasoning gave the best accuracy and cost less than routing.**
The [evaluation](../tests/evaluation/README.md) used 500 exact-answer cases
across eight task types with a 256-token output limit. The baseline was Luna
with low reasoning. These tasks do not measure open-ended writing quality.

| Configuration | Exact matches | Mean time | Estimated USD per 1,000 requests |
| --- | ---: | ---: | ---: |
| Luna, none | 332/500 | 0.76 s | 0.0102 |
| Luna, low | 493/500 | 0.94 s | 0.0295 |
| Routed, including Decisions | 398/500 | 1.15 s | 0.0475 |

Decisions chose none 403 times and low 95 times. Two timeouts fell back to
none. On 498 fully priced pairs, routing cost **61% more** (95% interval
48–75%). Decision fees alone exceeded the fixed baseline's total token cost.

Routing lost **19 accuracy points** (13–25). In **97/500** cases (19.4%, interval
14–26%), it used none and failed where low passed. All three experimental
targets were missed. Intervals resample 84 groups of related tasks. Results
apply to this workload and configuration. Estimates used the prices bundled
with revision `92a9e20`. The router now reports token usage only.

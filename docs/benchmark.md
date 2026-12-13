<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# Routing benchmark · Luna, Terra and Sol

13 December 2026 · Tested with [v0.1.0](https://github.com/7a-i-m/autollm-router/tree/v0.1.0) ·
[Router configuration](../tests/evaluation/luna-terra-sol.yaml) · [Trial data (CSV)](benchmark.csv)

**AutoLLM answered 190 of 200 requests correctly.** Terra and Sol each
answered 198 correctly. Compared with using Sol for every request, routing
cost an estimated **13.9% less**, took **0.79 seconds longer** on average
and missed eight more answers.

We asked 100 questions twice. Each fixed model and the router generated a
fresh answer each time. The routed measurements include model selection.
Accuracy and latency cover all 200 requests per configuration. Cost comparisons
use the same 199 requests with complete token counts for all four configurations.

| Configuration | Exact matches | Accuracy | Median | P95 | USD per 1,000 requests |
| --- | ---: | ---: | ---: | ---: | ---: |
| Luna · low | 159/200 | 79.5% | 0.94 s | 11.85 s | 0.215 |
| Terra · medium | 198/200 | 99.0% | 1.32 s | 17.07 s | 1.472 |
| Sol · medium | 198/200 | 99.0% | 1.13 s | 9.59 s | 1.534 |
| **AutoLLM** | **190/200** | **95.0%** | **1.30 s** | **12.34 s** | **1.320** |

[![Mean time and estimated cost per 1,000 requests. Luna took 2.91 seconds and cost $0.215, Terra 3.95 seconds and $1.472, Sol 2.40 seconds and $1.534, and AutoLLM 3.19 seconds and $1.320.](benchmark-performance.svg)](benchmark-performance.svg)

Luna had the lowest cost and median latency. Sol had the fastest mean and
P95. Terra matched Sol's accuracy at a slightly lower cost.

## Which requests went to each model?

Luna made the routing decisions. The [routing policy](../tests/evaluation/luna-terra-sol.yaml)
favors Luna for routine tasks, including several straightforward operations.
It directs tasks with dependent steps and exceptions to Terra, and tasks that
require a strategy or involve interacting constraints to Sol. The router saw
the task text without difficulty labels or answer keys.

[![Models used across both rounds. Luna handled all 60 easy requests. Luna handled 74 intermediate requests and Terra handled six. Of 60 advanced requests, Luna handled four, Terra 29 and Sol 27.](benchmark-routing.svg)](benchmark-routing.svg)

All three models were eligible every time. The same model answered each
question in both rounds with one exception. On `advanced-logic-02`, a decision
timed out after two seconds in round one and Terra answered as the fallback.
In round two the router selected Sol. Both routed answers missed the key.

| Exact matches across both rounds | Luna | Terra | Sol | AutoLLM |
| --- | ---: | ---: | ---: | ---: |
| Easy | 60/60 | 60/60 | 60/60 | 60/60 |
| Intermediate | 76/80 | 80/80 | 80/80 | 76/80 |
| Advanced · synthetic | 11/40 | 38/40 | 38/40 | 34/40 |
| Advanced · BIG-Bench Extra Hard | 12/20 | 20/20 | 20/20 | 20/20 |

**Eight of the ten routed misses came from Luna.** Four were intermediate
tasks. The other four came from two conditional probability questions about
dice. The router sent both questions to Luna in both rounds. Fixed Terra and
Sol answered all four correctly.

## How much did model selection help?

A model can give different answers to the same question. To evaluate model
selection separately, we scored each request using the fixed answer from
the model that actually served it, for that question and round.

- The selected models answered **32 of fixed Luna's 41 misses** correctly
  and retained all 159 of its correct answers. That gives **191/200** using
  the fixed answers. The router's own generations scored 94/100 in round one
  and 96/100 in round two.
- All 32 gains came from advanced questions. On intermediate tasks the router
  sent six requests to Terra. Fixed Luna already answered all six correctly.
  The four intermediate requests that fixed Luna missed all stayed on Luna.

Advanced questions accounted for 30% of requests and **95.4% of routed cost**
on the fully priced sample. That limits how much the router can save by
using Luna on routine work.

## How much did caching matter?

When requests share text, the provider can reuse earlier input at a lower rate.
For example, Sol's ordinary input rate was $2 per million tokens. Reading the
same text from cache cost $0.10 per million.

On the 199 matched requests, routed generation recorded 9,563 cached input
tokens and 1,573 cache writes. Fixed Sol recorded 5,568 of each. Both estimates
below include the cost of the router's decisions.

| Pricing for the same 199 requests | AutoLLM | Fixed Sol | Savings vs Sol |
| --- | ---: | ---: | ---: |
| Reported cache reads and writes | $0.26268 | $0.30518 | 13.9% |
| Every input token at its model's ordinary rate | $0.27493 | $0.31298 | 12.2% |

The second row changes only the prices applied to input tokens, including
Decisions. It keeps all answers and token counts fixed. Both savings estimates
fall short of the [evaluation target](../tests/evaluation/README.md#reading-the-json-report)
of 30%.

## Method and data

- **Questions.** We used 90 synthetic tasks and 10 selected examples from
  [BIG-Bench Extra Hard](https://github.com/google-deepmind/bbeh/tree/80d12ca916b7158f22293fcf3144f4d3d854d4be)
  across arithmetic, logic, scheduling, counting, brackets and sorting. The
  sample favors short, verifiable answers. It does not measure open-ended
  writing or represent a production traffic mix.
- **Scoring.** A completed answer had to match the key exactly after trimming
  surrounding whitespace. Each round used 82 Responses and 18 Chat Completions
  questions, with no tools or streaming and a 4,096-token output limit.
  All 800 generations completed. No answer hit the limit.
- **Timing.** We shuffled request order and ran up to 14 requests concurrently.
  Times run from proxy admission through completion. P95 is the 190th fastest
  of 200 responses. The 200 decision attempts averaged 331 ms including the timeout.
- **Cost.** Reported tokens across the four configurations cost an estimated
  $0.93817. The routed share was $0.27398, including $0.01008 for 199 completed
  decisions and $0.01130 for the fallback generation. The timed-out decision
  returned no usage, so its charge is unknown. The per-1,000 figures exclude
  that question in round one for every configuration and extrapolate from
  the remaining 199 matched requests.

<details>
<summary>Check the estimates with the trial data</summary>

Each [CSV row](benchmark.csv) records one generation. Match rows by `question`
and `round`. The `configuration` column identifies the fixed model or AutoLLM,
and `model` identifies the generator. A `correct` value of 1 means an exact match.
The `seconds` and `usd` columns include the decision when applicable. On the
`decision_timeout` row, `generation_usd` is known and the missing decision
usage, `decision_usd` and total `usd` fields are blank.

We used the following [generation](https://developers.openai.com/api/docs/pricing)
and [Decisions](https://developers.openai.com/api/docs/guides/decisions#pricing-and-availability)
rates in USD per million tokens for standard, short-context requests.

| Model | Input | Cached input | Cache write | Output |
| --- | ---: | ---: | ---: | ---: |
| Luna | 0.10 | 0.01 | 0.125 | 0.50 |
| Terra | 1.00 | 0.05 | 1.25 | 5.00 |
| Sol | 2.00 | 0.10 | 2.50 | 10.00 |
| Luna Decisions | 0.10 | 0.01 | 0.125 | 0.00 |

Multiply each token count by its rate, sum the products and divide by one
million. The input categories are disjoint. Output includes reasoning tokens.
Use the columns prefixed with `decision_` for the selection call. To reproduce
the second pricing scenario, use the input rate for all three input categories.

</details>

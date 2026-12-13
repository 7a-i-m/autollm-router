<!-- SPDX-FileCopyrightText: 2026 AutoLLM Router contributors -->
<!-- SPDX-License-Identifier: GPL-3.0-only -->

# Comparing quality and cost

Run `uv run pytest tests/evaluation` offline to check scoring, accounting and
compatibility with mocks. The five [smoke cases](smoke.yaml) are too few to
estimate quality or savings.

**This command makes paid requests.** Set `OPENAI_API_KEY` in `.env` for a
project with a spending limit.
The [Luna configuration](../lowcost.yaml) compares reasoning efforts `none`
and `low`. Five cases make 15 generation calls and five Decisions calls,
plus at most five fallback attempts.

```sh
uv run --env-file .env python -m tests.evaluation.evaluate --live \
  --config tests/lowcost.yaml --fixed quick reasoned --standard reasoned
```

The harness runs each case through the router and each compatible fixed
configuration. List every configuration once in `--fixed`, from least to most
capable. This order only affects evaluation. Choose `--standard` before testing
(Sol Medium if compatible). Use `--catalog PATH` to replace the bundled catalog.

## Prepare a representative test

1. Pass `--cases PATH` with 500–1,000 independent cases held out from tuning.
   Cover writing, translation, code, math, analysis, documents, multimodal
   and multi-turn tasks. Use approved synthetic or anonymized inputs.
2. Follow [smoke.yaml](smoke.yaml). Give each case a unique `id` and a
   non-streaming `payload` with either `messages` or `input`. Include histories
   and attachments inline. Set output limits and `store` where supported.
3. Supply either `expected` (exact match after trimming the answer, 100 or 0)
   or a `rubric` for blind human scoring. Weight accuracy, completeness,
   instructions and style out of 100. Define disqualifying errors and calibrate
   reviewers on separate data. Keep terminal recordings off during review.
   Scores of **80 or higher** pass. Failed, incomplete or empty answers score zero.
4. Freeze the revision, catalog, policy, models and budgets. Save the report's
   configuration and case hashes. The harness shuffles runs per case with seed
   712. Provider load, caching and sampling can still vary.

## Reading the JSON report

| Metric | Calculation | Target |
| --- | --- | --- |
| Savings | 1 − routed cost / standard cost across fully priced pairs | ≥30% |
| Quality loss | Mean standard score minus routed score across compatible pairs | <5 points |
| Under-routing | Share of cases with a known selection where it failed and a higher-ranked choice passed | <5% |

Check coverage, errors, fallbacks and latency before comparing targets. Costs
include Decisions, cache rates, retries and reported reasoning tokens. Partial
prices are excluded. A zero baseline makes savings undefined. The `oracle`
uses the cheapest passing fixed choice where all passing costs are known
and excludes decision fees.

The 95% intervals use 1,000 paired bootstrap samples. They reflect variation
across cases only. Missing bounds indicate too few cases or an undefined result.

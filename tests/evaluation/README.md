<!--
SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
SPDX-License-Identifier: GPL-3.0-only
-->

# Comparing quality and cost

The offline test runs the five synthetic cases in [smoke.yaml](smoke.yaml)
against deterministic HTTP mocks. It checks report arithmetic, account usage
and handling of incompatible configurations. It provides no evidence of live
model quality.

```sh
uv run pytest tests/evaluation
```

The following command **makes paid API requests** for all compatible fixed
models and the routed arm. Use a dedicated provider project with a spending
limit. With the example configuration, five fully compatible cases can make
20 generation requests plus five Decisions requests and up to five additional
generation attempts on safe fallbacks. Check availability and pricing before
opting in.

```sh
uv run --env-file .env python -m tests.evaluation.evaluate --live \
  --config autollm.example.yaml --fixed lowcost normal premium --standard normal
```

For another deployment pass its YAML, any complete replacement catalog with
`--catalog`, and the corresponding names. The harness loads the application
in-process and sends each independent case through the regular HTTP handlers.
The direct arm keeps the original YAML. Each comparison arm exposes one named
configuration and has no alternative fallback. Use `--fixed` to pre-register all
names in order of increasing expected capability for this experiment. Only
the evaluation calculation uses this order. Set `--standard` in advance to Sol
Medium when available. Fixed configurations excluded by the catalog for a
case are counted as incompatible and skipped. The proxy still attempts each
direct case. A failed HTTP request scores zero.

## Register the experiment before running it

1. Reserve an independent set of 500–1,000 representative cases covering
   writing, translation, code, mathematics, analysis, documents, multimodal
   input and multi-turn histories. Keep examples used for prompt or description
   tuning separate. Use approved, synthetic or anonymized data. Supply
   self-contained histories and inline attachments so the arms can run
   independently. Use `--cases PATH` for this YAML file.
2. Give each case a unique `id` and a non-streaming OpenAI `payload` containing
   `messages` or `input`. Set output limits and `store` explicitly when supported.
   The harness supplies the virtual model. Include either an `expected` string
   for exact text matching after trimming surrounding whitespace (100 or 0
   points), or a `rubric` string for interactive human review. The latter
   displays the escaped request and response on the terminal without the
   selected model. Avoid recording the terminal. Define weighted factual
   accuracy, completeness, instruction following and style criteria for each
   writing task, totaling 100 points. Calibrate reviewers on separate data.
   Predefine any disqualifying errors. A satisfactory answer scores at least
   80. Review disagreements independently where resources permit.
3. Freeze the code revision, catalog, candidate descriptions, policy, model
   versions, budgets, scoring rules and standard configuration. Record the
   hashes printed with the report. The order of arms within each case is
   shuffled with seed 712. Provider sampling, service load and cache hits can
   still vary between runs. Use independent replicates when budget permits.

## Reading the JSON report

- Each arm reports mean score, mean elapsed proxy time, HTTP outcomes, attempt
  counts, reported output tokens including reasoning, mean estimated USD for
  fully priced calls and the number of such calls. Accounting comes from the
  proxy trace and includes decision, cache and generation attempts. Missing or
  partial pricing excludes a case from price comparisons. An unavailable cost
  is never treated as zero.
- Quality loss is the standard score minus the routed score on compatible
  pairs. Savings are one minus total routed cost divided by total standard
  cost on fully priced pairs. A zero denominator gives an unknown result.
- Under-routing is the fraction of routed cases with a known executed
  configuration that scored below 80 while a higher-ranked fixed arm passed.
  Review unassigned requests and low coverage separately. The report includes
  decision choices, final configuration counts and fallback reasons.
- The retrospective oracle takes the cheapest passing fixed configuration
  for each case with a pass and known costs for all passing candidates. Its
  estimate has no routing fee and is an optimistic reference.
- Intervals use 1,000 paired bootstrap resamples of independent cases.
  A missing interval indicates insufficient support or an undefined ratio.
  Intervals omit model drift, systematic judging bias, price changes and
  repeat-generation variance. Group related tasks into independent cases
  before using these intervals.

Experimental targets are at least 30% savings, less than five points of mean
quality loss and under 5% under-routing. Do not draw conclusions from smoke
cases or a subset with substantial missing prices or incompatible standard
cases. Inspect coverage, failures and uncertainty before judging the targets.

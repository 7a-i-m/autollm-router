# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Compare direct routing with fixed configurations on independent, non-streaming cases."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import random
import secrets
import sys
from collections import Counter
from contextlib import AsyncExitStack
from math import isfinite
from pathlib import Path
from statistics import mean
from typing import Annotated, Literal

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from autollm_router.api import create_app
from autollm_router.catalog import Catalog, load_catalog
from autollm_router.config import Config, Settings, load_config, read_settings

THRESHOLD = 80
SEED = 712

type TokenRates = dict[
    Literal["input", "output", "cached_input", "cache_write", "cache_write_12h"],
    Annotated[float, Field(ge=0)],
]


class Rates(Settings):
    """Optional benchmark assumptions in USD per million tokens."""

    decision: TokenRates = Field(default_factory=dict)
    generation: dict[str, TokenRates]

    def estimate(self, usage: list[dict]) -> float | None:
        """Require reported usage and a rate for every token category used on every attempt."""
        if not usage:
            return None
        total = 0.0
        for attempt in usage:
            rates = (
                self.decision
                if attempt["phase"] == "decision"
                else self.generation.get(attempt["configuration"], {})
            )
            if not attempt["tokens"]:
                return None
            # Output already includes reasoning tokens.
            for kind, count in attempt["tokens"].items():
                if count:
                    if kind not in rates:
                        return None
                    total += count / 1_000_000 * rates[kind]
        return total if isfinite(total) else None


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    payload: dict
    expected: str | None = None
    rubric: str | None = None

    @model_validator(mode="after")
    def check(self):
        if (self.expected is None) == (self.rubric is None):
            raise ValueError("Supply exactly one objective answer or human rubric")
        if ("input" in self.payload) == ("messages" in self.payload) or self.payload.get("stream"):
            raise ValueError("Supply one non-streaming messages or input payload")
        return self

    @property
    def endpoint(self) -> str:
        return "responses" if "input" in self.payload else "chat/completions"

    def grade(self, answer: str) -> int:
        if self.expected is not None:
            return 100 if answer.strip() == self.expected else 0
        # Display escaped text and keep the configuration hidden from the human reviewer.
        print(json.dumps([self.payload, self.rubric, answer]), file=sys.stderr)
        while True:
            print("Score (0-100): ", file=sys.stderr, end="", flush=True)
            reply = input().strip()
            if reply.isdecimal() and 0 <= int(reply) <= 100:
                return int(reply)


class Accounting(logging.Handler):
    """Capture one structured log per serial request. Never persist answer text."""

    entry: dict | None = None

    def emit(self, record: logging.LogRecord) -> None:
        self.entry = json.loads(record.getMessage())


def answer_text(endpoint: str, data: dict) -> str:
    """Extract completed answers only. Reasoning and tool items may have null content."""
    if endpoint == "responses":
        if data.get("status", "completed") != "completed":
            return ""
        return "".join(
            part["text"]
            for item in data.get("output") or []
            if item.get("type", "message") == "message"
            for part in item.get("content") or []
            if part.get("type") == "output_text" and isinstance(part.get("text"), str)
        )
    choices = data.get("choices")
    if not choices or choices[0].get("finish_reason", "stop") != "stop":
        return ""
    text = (choices[0].get("message") or {}).get("content")
    return text if isinstance(text, str) else ""


async def evaluate(
    config: Config,
    catalog: Catalog,
    cases: list[Case],
    fixed: list[str],
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict]:
    if len(set(fixed)) != len(fixed) or set(fixed) != set(config.models):
        raise ValueError("Rank each configured model exactly once")
    rng = random.Random(SEED)
    rows = []
    async with AsyncExitStack() as stack:
        logger = logging.getLogger("autollm_router.monitoring")
        accounting = Accounting()
        stack.callback(logger.setLevel, logger.level)
        stack.callback(setattr, logger, "propagate", logger.propagate)
        logger.propagate = False
        logger.setLevel(logging.INFO)
        logger.addHandler(accounting)
        stack.callback(logger.removeHandler, accounting)
        clients = {}
        # None denotes the unmodified proxy. Each baseline uses exactly one configured model.
        for name in [None, *fixed]:
            arm = (
                config
                if name is None
                else config.model_copy(
                    update={"models": {name: config.models[name]}, "fallback": [name]}
                )
            )
            app = create_app(arm, catalog, transport)
            await stack.enter_async_context(app.router.lifespan_context(app))
            client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://proxy",
                headers={"Authorization": f"Bearer {os.environ['AUTOLLM_API_KEY']}"},
            )
            clients[name] = await stack.enter_async_context(client)
        for case in cases:
            excluded = catalog.exclusions(config, case.endpoint, case.payload)
            row = {}
            order = list(clients)
            rng.shuffle(order)
            for name in order:
                if name is not None and name in excluded:
                    continue
                accounting.entry = None
                result = await clients[name].post(
                    f"/v1/{case.endpoint}", json={**case.payload, "model": config.model_name}
                )
                entry = accounting.entry
                if entry is None:
                    raise RuntimeError("Missing proxy accounting log")
                score = 0
                if result.is_success and entry["result"] == "ok":
                    answer = answer_text(case.endpoint, result.json())
                    if answer.strip():
                        score = case.grade(answer)
                row[name] = {
                    "score": score,
                    "status": result.status_code,
                    "configuration": entry["configuration"],
                    "choice": entry["choice"],
                    "seconds": entry["seconds"]["duration"],
                    "fallbacks": entry["fallbacks"],
                    "usage": entry["usage"],
                }
            rows.append(row)
    return rows


def interval(samples: list, metric) -> dict:
    """Paired bootstrap over independent cases, keeping each case's arms together."""
    value = metric(samples) if samples else None
    bounds = None
    if value is not None and len(samples) > 1:
        rng = random.Random(SEED)
        estimates = [metric(rng.choices(samples, k=len(samples))) for _ in range(1000)]
        if None not in estimates:
            estimates.sort()
            bounds = [estimates[24], estimates[974]]
    return {"estimate": value, "bootstrap_95": bounds, "cases": len(samples)}


def savings(pairs: list) -> float | None:
    baseline = sum(pair[1] for pair in pairs)
    return 1 - sum(pair[0] for pair in pairs) / baseline if baseline > 0 else None


def summary(rows: list[dict], fixed: list[str], standard: str, rates: Rates | None = None) -> dict:
    """Score the same trials with or without an optional benchmark rate sheet."""
    costs: list[dict[str | None, float]] = []
    if rates:
        for row in rows:
            costs.append(
                {
                    name: value
                    for name, trial in row.items()
                    if (value := rates.estimate(trial["usage"])) is not None
                }
            )

    def arm(name: str | None):
        trials = [row[name] for row in rows if name in row]
        usage = [u for t in trials for u in t["usage"]]
        totals = {"decision": Counter(), "generation": Counter()}
        for attempt in usage:
            if attempt["tokens"]:
                totals[attempt["phase"]].update(attempt["tokens"])
        result = {
            "cases": len(trials),
            "incompatible": len(rows) - len(trials),
            "http_status": Counter(t["status"] for t in trials),
            "mean_score": mean(t["score"] for t in trials) if trials else None,
            "mean_seconds": mean(t["seconds"] for t in trials) if trials else None,
            "attempts": Counter(u["phase"] for u in usage),
            "missing_usage": Counter(u["phase"] for u in usage if u["tokens"] is None),
            "reported_tokens": totals,
        }
        if rates:
            priced = [c[name] for c in costs if name in c]
            result["priced_cases"] = len(priced)
            result["mean_priced_usd"] = mean(priced) if priced else None
        return result

    pairs = [(row[None], row[standard]) for row in rows if standard in row]
    under = []
    oracle = []
    acceptable = 0
    for i, row in enumerate(rows):
        direct = row[None]
        passed = [n for n in fixed if n in row and row[n]["score"] >= THRESHOLD]
        if passed:
            acceptable += 1
            if rates and all(n in costs[i] for n in passed):
                oracle.append(min(costs[i][n] for n in passed))
        if direct["configuration"] in fixed:
            rank = fixed.index(direct["configuration"])
            under.append(
                direct["score"] < THRESHOLD and any(n in passed for n in fixed[rank + 1 :])
            )
    report = {
        "direct": arm(None),
        "fixed": {n: arm(n) for n in fixed},
        "standard": standard,
        "acceptable_score": THRESHOLD,
        "executed": Counter(row[None]["configuration"] for row in rows),
        "choices": Counter(row[None]["choice"] for row in rows if row[None]["choice"]),
        "fallbacks": Counter(cause for row in rows for cause in row[None]["fallbacks"]),
        "quality_loss_points": interval([b["score"] - a["score"] for a, b in pairs], mean),
        "under_routing_fraction": interval(under, mean),
    }
    if rates:
        priced_pairs = [(c[None], c[standard]) for c in costs if None in c and standard in c]
        report["savings_fraction"] = interval(priced_pairs, savings)
        report["oracle"] = {
            "cases_with_acceptable_fixed": acceptable,
            "priced_cases": len(oracle),
            "mean_priced_usd": mean(oracle) if oracle else None,
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Allow paid requests")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--rates", type=Path, help="Optional benchmark token rates in YAML")
    parser.add_argument(
        "--fixed", nargs="+", required=True, help="Names in ascending capability order"
    )
    parser.add_argument("--standard", required=True)
    parser.add_argument("--cases", type=Path, default=Path(__file__).with_name("smoke.yaml"))
    args = parser.parse_args()
    if args.standard not in args.fixed:
        parser.error("--standard must name a fixed configuration")
    # The in-process client and proxy share a disposable key, even with a blank .env entry.
    os.environ["AUTOLLM_API_KEY"] = secrets.token_hex(32)
    catalog = load_catalog(args.catalog)
    config = load_config(args.config, catalog)
    rates = read_settings(args.rates, Rates) if args.rates else None
    if rates and set(rates.generation) - set(config.models):
        parser.error("Unknown configuration in --rates")
    payload = args.cases.read_bytes()
    cases = TypeAdapter(list[Case]).validate_python(yaml.safe_load(payload))
    if not cases or len({case.id for case in cases}) < len(cases):
        parser.error("Supply cases with unique IDs")
    rows = asyncio.run(evaluate(config, catalog, cases, args.fixed))
    report = summary(rows, args.fixed, args.standard, rates)
    if args.rates:
        report["rates_sha256"] = hashlib.sha256(args.rates.read_bytes()).hexdigest()
    report["cases_sha256"] = hashlib.sha256(payload).hexdigest()
    report["config_sha256"] = hashlib.sha256(args.config.read_bytes()).hexdigest()
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()

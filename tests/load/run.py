# SPDX-FileCopyrightText: 2026 AutoLLM Router contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Run three local ASGI servers on ephemeral loopback ports and drive a synthetic load."""

import argparse
import asyncio
import csv
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from collections import Counter, defaultdict, deque
from contextlib import ExitStack, contextmanager
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from typing import BinaryIO

import httpx
import psutil

from tests.load.workload import generation, verify


def timings(log: BinaryIO):
    """Reduce the proxy's structured logs to bounded samples. Preserve server errors."""
    samples: deque[dict] = deque(maxlen=10000)
    outcomes: dict[str, Counter[str]] = defaultdict(Counter)
    for line in log:
        if not line.startswith(b'{"request_id"'):
            sys.stderr.buffer.write(line)
            continue
        event = json.loads(line)
        outcome = f"{event['endpoint']} HTTP {event['status']} {event['result']}"
        path = " -> ".join(event["fallbacks"]) or "no fallback"
        outcomes[outcome][path] += 1
        if event["result"] == "ok" and event["endpoint"] in ("responses", "chat/completions"):
            samples.append(event["seconds"])
    print(json.dumps({"proxy_outcomes_by_fallback": outcomes}))
    if samples:
        stages = {}
        for stage in ("wait", "filtering", "decision", "routing", "ttft", "upstream"):
            values = [1000 * row[stage] for row in samples if row[stage] is not None]
            if values:
                stages[stage] = percentiles(values)
        print(json.dumps({"proxy_ms": stages, "sample_size": len(samples)}))


@contextmanager
def server(app: str, **env: str):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        command = [
            sys.executable,
            "-m",
            "uvicorn",
            app,
            "--fd",
            str(sock.fileno()),
            "--no-access-log",
            "--log-level",
            "warning",
        ]
        proc = subprocess.Popen(
            command,
            env={**os.environ, **env},
            pass_fds=(sock.fileno(),),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE if app == "autollm_router.main:app" else None,
        )
    reader = None
    if proc.stderr is not None:
        reader = Thread(target=timings, args=(proc.stderr,))
        reader.start()
    try:
        with httpx.Client(trust_env=False) as client:
            for _ in range(150):
                if proc.poll() is not None:
                    raise RuntimeError(f"{app} exited during startup")
                try:
                    if client.get(f"{url}/ready").is_success:
                        break
                except httpx.ConnectError:
                    pass
                time.sleep(0.1)
            else:
                raise TimeoutError(f"{app} did not become ready")
        yield url, proc.pid
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if reader:
            reader.join()


def configuration(directory: Path, servers: dict[str, str]) -> dict[str, str]:
    config = {
        "providers": {n: {"base_url": f"{url}/v1"} for n, url in servers.items()},
        "decision_model": {"provider": "alpha", "model": "judge"},
        "models": {
            n: {"provider": n, "model": f"{n}-model", "description": f"Requests prefixed by {n}-"}
            for n in servers
        },
        "fallback": list(servers),
    }
    catalog = {
        "destinations": {
            f"{url}/v1": {
                "operations": ["files", "containers", "responses"],
                "models": {
                    f"{n}-model": {
                        "endpoints": ["chat/completions", "responses"],
                        "features": ["code_interpreter", "files"],
                    },
                },
            }
            for n, url in servers.items()
        }
    }
    env = {"AUTOLLM_API_KEY": secrets.token_hex(24)}
    for key, data in (("AUTOLLM_CONFIG", config), ("AUTOLLM_CATALOG", catalog)):
        path = directory / f"{key}.yaml"
        path.write_text(json.dumps(data))
        env[key] = str(path)
    return env


def percentiles(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {f"p{p}": round(ordered[ceil(p * len(values) / 100) - 1], 2) for p in (50, 95, 99)}


async def burst(proxy: str, token: str, servers: dict[str, str]):
    first_ms: list[float] = []
    total_ms: list[float] = []
    counts: Counter[str] = Counter()
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        httpx.AsyncClient(base_url=proxy, headers=headers, trust_env=False, timeout=20) as client,
        httpx.AsyncClient(trust_env=False) as control,
    ):

        async def slots() -> list[str]:
            result = await client.get("/metrics")
            result.raise_for_status()
            return [
                line
                for line in result.text.splitlines()
                if line.startswith(("autollm_active_requests ", "autollm_waiting_requests "))
            ]

        async def one(index: int, batch: int, barrier: asyncio.Barrier):
            account = "alpha" if index % 2 else "beta"
            chat = batch > 0 and index % 4 < 2
            key = f"{account}-hold-{batch}-{index}"
            path, body = generation(chat, key)
            events = []
            start = time.perf_counter()
            async with client.stream("POST", path, json=body) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    if not events:
                        first_ms.append(1000 * (time.perf_counter() - start))
                    events.append(line[6:])
                    # Round 1 downloads cited files while all 50 SSE requests are open.
                    # Upstreams cannot finish any response until all first chunks arrive.
                    if batch == 0 and len(events) == 2:
                        url = f"/v1/containers/cntr-{key}/files/file-{key}/content"
                        async with client.stream("GET", url) as file:
                            file.raise_for_status()
                            lines = file.aiter_lines()
                            assert await anext(lines) == "request"
                            await release(barrier)
                            assert [s async for s in lines] == [key]
                        counts["downloads"] += 1
                    if batch > 0 and len(events) == 1:
                        await release(barrier)
            verify(events, chat, key)
            total_ms.append(1000 * (time.perf_counter() - start))
            counts[f"{account}{path}"] += 1

        async def release(barrier: asyncio.Barrier):
            if await barrier.wait() == 0:
                for url in servers.values():
                    (await control.post(f"{url}/release")).raise_for_status()

        initial = await slots()
        assert len(initial) == 2
        for batch in range(10):
            barrier = asyncio.Barrier(50)
            async with asyncio.timeout(20), asyncio.TaskGroup() as group:
                for index in range(50):
                    group.create_task(one(index, batch, barrier))

        path, body = generation(True, "alpha-refuse")
        assert (await client.post(path, json=body)).status_code == 400
        path, body = generation(False, "beta-abort")
        assert "simulated failure" in (await client.post(path, json=body)).text
        path, body = generation(True, "alpha-hold-cancel")
        async with client.stream("POST", path, json=body) as response:
            assert "alpha-hold-cancel" in await anext(response.aiter_lines())
        # A disconnected client must release the slot even while upstream is stalled.
        async with asyncio.timeout(5):
            for _ in range(100):
                if await slots() == initial:
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("Admission slots did not recover")
        (await control.post(f"{servers['alpha']}/release")).raise_for_status()
    print(
        json.dumps(
            {
                "synthetic": True,
                "completed": counts,
                "first_event_ms": percentiles(first_ms),
                "duration_ms": percentiles(total_ms),
            }
        )
    )


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--users", type=int, help="Run Locust with this many users instead of bursts"
    )
    parser.add_argument("--duration", default="15m")
    parser.add_argument("--delay", type=float, help="Simulated response duration in seconds")
    parser.add_argument("--csv", help="Locust CSV output prefix")
    args = parser.parse_args()
    delay = args.delay if args.delay is not None else (0.5 if args.users else 0.02)
    with ExitStack() as stack:
        directory = Path(stack.enter_context(TemporaryDirectory()))
        urls = {}
        for name in ("alpha", "beta"):
            options = {"SIM_NAME": name, "SIM_DELAY": str(delay * (1 if name == "alpha" else 2))}
            url, _ = stack.enter_context(server("tests.load.simulator:app", **options))
            urls[name] = url
        env = configuration(directory, urls)
        proxy, pid = stack.enter_context(server("autollm_router.main:app", **env))
        process = psutil.Process(pid)
        process.cpu_percent()
        rss = [process.memory_info().rss]
        cpu = []
        status = 0
        if args.users:
            command = [
                sys.executable,
                "-m",
                "locust",
                "-f",
                "tests/load/locustfile.py",
                "--host",
                proxy,
                "--headless",
                "--users",
                str(args.users),
                "--spawn-rate",
                str(args.users),
                "--run-time",
                args.duration,
                "--stop-timeout",
                "45",
            ]
            samples = None
            if args.csv:
                command.extend(("--csv", args.csv, "--csv-full-history"))
                history = stack.enter_context(
                    open(f"{args.csv}_proxy.csv", "w", newline="", buffering=1)
                )
                samples = csv.writer(history)
                samples.writerow(["timestamp", "cpu_percent", "rss_bytes", "open_fds"])
            with subprocess.Popen(command, env={**os.environ, **env}) as locust:
                while locust.poll() is None:
                    time.sleep(1)
                    cpu.append(process.cpu_percent())
                    rss.append(process.memory_info().rss)
                    if samples:
                        samples.writerow([int(time.time()), cpu[-1], rss[-1], process.num_fds()])
                status = locust.returncode
        else:
            asyncio.run(burst(proxy, env["AUTOLLM_API_KEY"], urls))
            cpu.append(process.cpu_percent())
            rss.append(process.memory_info().rss)
        print(
            json.dumps(
                {
                    "proxy_cpu_percent": percentiles(cpu),
                    "proxy_rss_bytes": {"start": rss[0], "max_sampled": max(rss), "end": rss[-1]},
                }
            )
        )
        raise SystemExit(status)


if __name__ == "__main__":
    run()

"""Benchmarks: gateway overhead, resilience to injected faults, and circuit breaking during an outage.

    python bench/run_benchmarks.py

Each scenario starts a real gateway process (uvicorn, 1 worker) on 127.0.0.1 with bench/bench.yaml and drives it
with an asyncio HTTP load generator on the same machine. Writes bench/results/benchmarks.json and a chart.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "bench" / "results"
PORT = 8090
URL = f"http://127.0.0.1:{PORT}"  # not "localhost": on Windows that tries IPv6 first and adds ~2 s per connection
KEY = "sk-demo-loadtest"


class Gateway:
    def __init__(self, **env):
        self.env = {**os.environ, "GATEWAY_CONFIG": "bench/bench.yaml", **env}

    def __enter__(self):
        self.proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "--factory", "gateway.app:create_app",
                                      "--port", str(PORT), "--log-level", "warning", "--no-access-log"],
                                     cwd=ROOT, env=self.env)
        for _ in range(100):
            try:
                if httpx.get(f"{URL}/healthz", timeout=1).status_code == 200:
                    return self
            except httpx.TransportError:
                time.sleep(0.2)
        raise RuntimeError("gateway did not start")

    def __exit__(self, *exc):
        self.proc.terminate()
        self.proc.wait(10)


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


async def load(route: str, n: int, concurrency: int) -> dict:
    sem = asyncio.Semaphore(concurrency)
    results = []
    body = {"model": route, "max_tokens": 16, "messages": [{"role": "user", "content": "the quick brown fox"}]}

    async with httpx.AsyncClient(base_url=URL, headers={"Authorization": f"Bearer {KEY}"}, timeout=30,
                                 limits=httpx.Limits(max_connections=concurrency)) as client:
        async def one():
            async with sem:
                t = time.perf_counter()
                try:
                    r = await client.post("/v1/chat/completions", json=body)
                except httpx.TransportError as e:  # counted as a failed request, not a crash
                    results.append({"status": 0, "ms": (time.perf_counter() - t) * 1000, "served_by": None,
                                    "primary_calls": 0, "transport_error": type(e).__name__})
                    return
                ms = (time.perf_counter() - t) * 1000
                d = r.json()
                g = d.get("x_gateway") or {}
                attempts = g.get("attempts") or d.get("error", {}).get("attempts") or []
                results.append({"status": r.status_code, "ms": ms, "served_by": g.get("served_by"),
                                "primary_calls": sum(1 for a in attempts if a["provider"] in ("dead", "flaky")
                                                     and not a["outcome"].startswith("skipped"))})

        t0 = time.perf_counter()
        await asyncio.gather(*(one() for _ in range(n)))
        wall = time.perf_counter() - t0

    ok = [r for r in results if r["status"] == 200]
    lat = [r["ms"] for r in results]
    served = {}
    for r in ok:
        served[r["served_by"]] = served.get(r["served_by"], 0) + 1
    return {"route": route, "requests": n, "concurrency": concurrency, "success_rate": round(len(ok) / n, 4),
            "throughput_rps": round(n / wall, 1), "p50_ms": round(pct(lat, 50), 1), "p95_ms": round(pct(lat, 95), 1),
            "p99_ms": round(pct(lat, 99), 1), "mean_ms": round(statistics.mean(lat), 1), "served_by": served,
            "transport_errors": sum(1 for r in results if r["status"] == 0),
            "upstream_attempts_on_failing_target": sum(r["primary_calls"] for r in results)}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    res: dict = {"machine": {"os": platform.platform(), "python": platform.python_version(),
                             "cpu_count": os.cpu_count()},
                 "notes": "Single uvicorn worker, in-process Redis (fakeredis), load generator on the same machine."}

    print("1/3 overhead (echo upstream answers instantly, so latency = gateway cost)")
    with Gateway():
        asyncio.run(load("echo", 200, 8))  # warm-up
        res["overhead_sequential"] = asyncio.run(load("echo", 500, 1))
        res["overhead_concurrent"] = asyncio.run(load("echo", 3000, 32))

    print("2/3 flaky upstream (30% injected 503s); circuit breaker off to isolate retry and fallback")
    with Gateway(CIRCUIT_THRESHOLD="1000000000"):
        res["flaky"] = [asyncio.run(load(r, 3000, 16))
                        for r in ("flaky-no-fallback", "flaky-retry", "flaky-fallback")]

    print("3/3 outage: primary hangs until its 1 s timeout; circuit breaker off vs on")
    with Gateway(CIRCUIT_THRESHOLD="1000000000"):
        off = asyncio.run(load("outage-fallback", 300, 8))
    with Gateway(CIRCUIT_THRESHOLD="3"):
        on = asyncio.run(load("outage-fallback", 300, 8))
    res["outage"] = {"breaker_off": off, "breaker_on": on}

    (OUT / "benchmarks.json").write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))
    chart(res)


def chart(res: dict) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 2, figsize=(11, 4.2))
    flaky = res["flaky"]
    labels = ["No retry,\nno fallback", "1 retry", "1 retry +\nfallback"]
    rates = [f["success_rate"] * 100 for f in flaky]
    bars = axes[0].bar(labels, rates, color=["#c44e52", "#dd8452", "#55a868"])
    axes[0].bar_label(bars, labels=[f"{r:.1f}%" for r in rates], padding=3)
    axes[0].set_ylim(0, 110)
    axes[0].set_ylabel("Requests answered (%)")
    axes[0].set_title("Upstream failing 30% of calls")

    o = res["outage"]
    names = ["Breaker off", "Breaker on"]
    p50 = [o["breaker_off"]["p50_ms"], o["breaker_on"]["p50_ms"]]
    p95 = [o["breaker_off"]["p95_ms"], o["breaker_on"]["p95_ms"]]
    x = range(2)
    b1 = axes[1].bar([i - 0.2 for i in x], p50, 0.4, label="p50", color="#4c72b0")
    b2 = axes[1].bar([i + 0.2 for i in x], p95, 0.4, label="p95", color="#8172b3")
    axes[1].bar_label(b1, fmt="%.0f ms", padding=3, fontsize=9)
    axes[1].bar_label(b2, fmt="%.0f ms", padding=3, fontsize=9)
    axes[1].set_xticks(list(x), names)
    axes[1].set_ylabel("Latency (ms)")
    axes[1].set_ylim(0, max(p95) * 1.25)
    axes[1].set_title("Primary down (1 s timeout), fallback healthy")
    axes[1].legend()
    fig.suptitle("LLM gateway resilience (300-3,000 requests per scenario)")
    fig.tight_layout()
    fig.savefig(OUT / "resilience.png", dpi=140)


if __name__ == "__main__":
    main()

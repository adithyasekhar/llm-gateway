"""Live run against real providers through a running gateway (config/gateway.yaml):

    uvicorn --factory gateway.app:create_app --port 8080     # in another terminal
    python bench/live_demo.py

Records which upstream served each request, every attempt, latency and cost, plus the rate-limit and budget
behaviour for the 'support' team. Writes bench/results/live_demo.json. Costs a fraction of a cent.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

URL = "http://127.0.0.1:8080"
OUT = Path(__file__).resolve().parent / "results" / "live_demo.json"
QUESTIONS = ["In one sentence, what does a circuit breaker do in a distributed system?",
             "Give one reason to put a gateway in front of LLM providers. One sentence.",
             "What is a token bucket rate limiter? One sentence."]


def ask(client, key, route, question, max_tokens=80):
    t = time.perf_counter()
    r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                    json={"model": route, "max_tokens": max_tokens, "messages": [{"role": "user", "content": question}]})
    row = {"route": route, "status": r.status_code, "latency_ms": round((time.perf_counter() - t) * 1000)}
    d = r.json()
    if r.status_code == 200:
        g = d["x_gateway"]
        row.update(served_by=g["served_by"], fell_back=g["fell_back"], cost_usd=g["cost_usd"], usage=d["usage"],
                   attempts=g["attempts"], answer=d["choices"][0]["message"]["content"][:200])
    else:
        row.update(error=d["error"]["code"], retry_after=r.headers.get("retry-after"))
    return row


def main():
    out = {"run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "requests": []}
    with httpx.Client(base_url=URL, timeout=300) as c:
        out["health"] = c.get("/healthz").json()["providers"]
        for route in ("smart", "fast", "open-weights"):
            for q in QUESTIONS:
                row = ask(c, "sk-demo-research", route, q)
                out["requests"].append(row)
                print(route, row["status"], row.get("served_by"), row["latency_ms"], "ms",
                      [a["outcome"] for a in row.get("attempts", [])])
        row = ask(c, "sk-demo-research", "local", QUESTIONS[0])
        out["requests"].append(row)
        print("local", row["status"], row.get("served_by"), row["latency_ms"], "ms")
        # The 'support' team is limited to 5 requests per minute.
        out["rate_limit_demo"] = [ask(c, "sk-demo-support", "echo", "ping")["status"] for _ in range(7)]
        print("support team, 7 quick requests:", out["rate_limit_demo"])
        out["usage_research"] = c.get("/v1/usage", headers={"Authorization": "Bearer sk-demo-research"}).json()
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()

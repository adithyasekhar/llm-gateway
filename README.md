# LLM Gateway: fallback routing, budgets and rate limits for every model call

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-OpenAI--compatible-009688?logo=fastapi&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-token%20buckets-DC382D?logo=redis&logoColor=white)
![AWS](https://img.shields.io/badge/AWS-Bedrock-FF9900?logo=amazonaws&logoColor=white)
![Databricks](https://img.shields.io/badge/Databricks-Foundation%20Model%20APIs-FF3621?logo=databricks&logoColor=white)
![Prometheus](https://img.shields.io/badge/Prometheus%20%2B%20Grafana-metrics-E6522C?logo=prometheus&logoColor=white)
![Tests](https://img.shields.io/badge/tests-42%20passing-brightgreen)

One OpenAI-compatible endpoint that every LLM call in a company goes through. Teams get their own API keys,
monthly budgets and rate limits. Each "model" a client asks for is a **route**: an ordered list of upstream
providers. When one fails, is throttled or is down, the gateway retries, fails over to the next, and stops calling
the broken one with a **circuit breaker**. Every request is metered in Prometheus and traced with OpenTelemetry.

**Providers:** Amazon Bedrock (Claude via the official Anthropic SDK, Nova via Converse), Databricks Foundation
Model APIs (Llama 4, Llama 3.x, GPT-OSS, Qwen, Gemma), Ollama (local models), and optionally the Claude API and
OpenAI.

## Results

### Live run on real providers (December 2026)

Run with [`bench/live_demo.py`](bench/live_demo.py); raw output in [`bench/results/live_demo.json`](bench/results/live_demo.json).
At the time, the AWS account was new, so Bedrock refused every call. That made it a real failover test.

| Route | What happened | Served by | Latency |
|---|---|---|---|
| `smart` | Claude on Bedrock returned 404 (model not enabled for the account), so the gateway **failed over** | Databricks Llama 4 Maverick | 0.9-1.6 s |
| `smart` | Databricks then returned a **real 429** (workspace rate limit); the gateway backed off, retried and succeeded | Databricks Llama 4 Maverick | 1.0 s |
| `fast` | Amazon Nova was throttled (account quota 0); retried once, then failed over | Databricks Llama 3.1 8B | 1.5-2.6 s |
| `fast` | After 3 consecutive Nova failures the **circuit opened**, so Nova was skipped without being called | Databricks Llama 3.1 8B | **0.5 s** |
| `open-weights` | Primary healthy | Databricks GPT-OSS 120B | 0.6 s |
| `local` | Local model on the same laptop | Ollama Gemma 4 | 13.2 s |

- **Rate limit:** the `support` team is allowed 5 requests a minute. Seven quick requests returned
  `200 ×5, 429 ×2`, each 429 with a `retry-after` header.
- **Cost:** all 10 routed answers cost **$0.00049**, tracked against the research team's $5 monthly budget.

### Resilience under injected faults

Run with [`bench/run_benchmarks.py`](bench/run_benchmarks.py): a real gateway process and 300-3,000 requests per
scenario, with fault-injecting test-double upstreams.

![Resilience benchmarks](bench/results/resilience.png)

| Scenario | Answered | p50 | p95 | Calls to the failing upstream |
|---|---|---|---|---|
| Upstream fails 30% of calls, no retry, no fallback | 70.6% | 47 ms | 75 ms | 3,000 |
| ... with 1 retry (exponential backoff + jitter) | 90.9% | 39 ms | 111 ms | 3,887 |
| ... with 1 retry + fallback target | **100%** | 39 ms | 110 ms | 3,877 |
| Primary hangs (1 s timeout), circuit breaker **off** | 100% | 1,022 ms | 1,047 ms | 300 |
| Primary hangs (1 s timeout), circuit breaker **on** | 100% | **26 ms** | **55 ms** | **8** |

The measured success rates match the theory: 70% with no retry, 1 − 0.3² = 91% with one retry. The circuit breaker
turns a dead upstream from a 1-second tax on *every* request into a cost paid only by the 8 requests already in
flight when it opened.

### Gateway overhead

An instant "echo" upstream isolates the gateway's own cost: auth, both rate-limit buckets, budget, routing,
metrics, tracing, JSON.

| Load | Median | p95 | Throughput |
|---|---|---|---|
| 1 request at a time | **4.5 ms** | 6.1 ms | 209 req/s |
| 32 concurrent | 112 ms (queueing) | 427 ms | 201 req/s |

Measured on one uvicorn worker on a Windows laptop, with the load generator on the same machine. Rate limiting ran
against **in-process fakeredis**, and profiling shows its Lua emulation takes about half of each request's time. A
real Redis server was not measured. One connection reset in 3,000 concurrent requests (0.03%) came from the Windows
networking stack and is reported as a failure.

## Architecture

```mermaid
flowchart LR
    C[Clients / apps<br/>OpenAI-compatible API] -->|Bearer team key| G
    subgraph G[LLM Gateway - FastAPI]
        A[Auth<br/>hashed keys -> team] --> B[Budget check<br/>monthly USD]
        B --> L[Rate limit<br/>2 token buckets, atomic Lua]
        L --> R[Router<br/>retry + backoff + fallback]
        R --> CB[Circuit breaker<br/>per target]
    end
    L <--> RD[(Redis)]
    B <--> RD
    CB --> P1[Bedrock<br/>Claude / Nova]
    CB --> P2[Databricks<br/>Llama, GPT-OSS, Qwen]
    CB --> P3[Ollama<br/>local]
    CB --> P4[Claude API / OpenAI<br/>optional]
    G -->|/metrics| PR[Prometheus] --> GF[Grafana dashboard]
    G -->|OTLP traces| J[Jaeger]
```

## How it works

**Routes and fallback.** Clients send `"model": "smart"`. [`config/gateway.yaml`](config/gateway.yaml) maps it to
targets in order:

```yaml
smart:
  retries: 1
  targets:
    - {provider: bedrock-claude, model: anthropic.claude-haiku-5-5, timeout_s: 30}
    - {provider: anthropic,      model: claude-haiku-5-5,           timeout_s: 30}
    - {provider: databricks,     model: databricks-llama-4-maverick, timeout_s: 30}
    - {provider: ollama,         model: gemma4,                     timeout_s: 180}
```

Every provider error is classified. **Retryable** errors (timeout, 429, 5xx, throttling) get one more try with
exponential backoff and jitter. **Non-retryable** errors (403, 404, bad credentials) fail over immediately.
Disabled providers (for example, no API key) are skipped. Every response reports which upstream served it and
every attempt made (a real response from the live run):

```json
"x_gateway": {"served_by": "databricks/databricks-llama-4-maverick", "fell_back": true, "cost_usd": 0.000083,
  "attempts": [{"provider": "bedrock-claude", "outcome": "error", "latency_ms": 501.3, "error": "HTTP 404: 404 The model 'anthropic.claude-haiku-5-5' does not exist"},
               {"provider": "anthropic", "outcome": "skipped_disabled", "error": "disabled in config"},
               {"provider": "databricks", "outcome": "ok", "latency_ms": 1101.0}]}
```

**Circuit breaker** ([`gateway/circuit.py`](gateway/circuit.py)). After 3 consecutive failures, a target is skipped
for 30 s. Then one probe request is let through: success closes the circuit, failure re-opens it. A probe abandoned
by a disconnecting client is released, so the circuit can't get stuck.

**Rate limits** ([`gateway/limits.py`](gateway/limits.py)). Each team has a requests-per-minute and a
tokens-per-minute bucket in Redis. One Lua script checks and charges **both atomically**, so a rejected request
consumes nothing and replicas can't race. Token cost is estimated before the call (characters / 4 + `max_tokens`)
and corrected to the real usage afterwards. Failed requests are refunded.

**Budgets.** Spend per team per calendar month, computed from each provider's real token counts and a price table
(Bedrock prices from the AWS Price List API, Databricks from its published DBU rates). A team over budget gets
`402 budget_exceeded`. It's a soft limit: requests already in flight can overshoot by their own cost.

**Errors** are OpenAI-shaped (`{"error": {"type", "code", "message"}}`): 401 bad key, 403 route not allowed,
402 over budget, 429 rate limited (with `retry-after`), 502 all upstreams failed (with the attempt list).

## Observability

`GET /metrics` exports Prometheus series, and [`deploy/grafana/dashboards/llm-gateway.json`](deploy/grafana/dashboards/llm-gateway.json)
(generated by [`scripts/make_dashboard.py`](scripts/make_dashboard.py)) charts them in 10 panels:

| Metric | Labels | Dashboard panel |
|---|---|---|
| `gateway_requests_total` | team, route, status | Requests/s by status; rate-limited and budget-blocked |
| `gateway_request_latency_seconds` | route | p50 / p95 by route |
| `gateway_upstream_attempts_total` | provider, model, outcome | Attempts by outcome |
| `gateway_upstream_latency_seconds` | provider | Upstream p95 |
| `gateway_fallbacks_total` | route, served_by | Fallback rate |
| `gateway_circuit_state` | target | Circuit state per target |
| `gateway_tokens_total`, `gateway_cost_usd_total` | team, provider | Tokens/min, cost/hour |
| `gateway_budget_spent_usd`, `gateway_budget_limit_usd` | team | Spend vs budget |

Every request is an OpenTelemetry trace (`gateway.request`, then one `upstream.attempt` span per try with the
`gen_ai.*` attributes), exported over OTLP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set.

## Run it

```bash
pip install -r requirements-dev.txt
pytest                                    # 42 tests, no network needed

# Local: in-process Redis, whichever providers have credentials
#   Databricks: `databricks auth login --profile aiml`   AWS: `aws login`   Ollama: running locally
GATEWAY_CONFIG=config/gateway.yaml uvicorn --factory gateway.app:create_app --port 8080

curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer sk-demo-research" -H "Content-Type: application/json" \
  -d '{"model": "smart", "max_tokens": 100, "messages": [{"role": "user", "content": "Hello"}]}'

python bench/run_benchmarks.py            # resilience + overhead benchmarks (no API calls)
python bench/live_demo.py                 # live run against the providers (costs a fraction of a cent)
```

The three `sk-demo-*` keys in the config are public demo keys. Create real ones with `python scripts/new_key.py`;
the config stores only their SHA-256 hashes.

**Full stack** (gateway, Redis, Prometheus, Grafana, Jaeger): `cd deploy && docker compose up --build`, then open
Grafana at http://localhost:3000.

## Status and limitations

- **Bedrock is wired in but unverified end to end.** The AWS account behind the live run was new, with every
  Bedrock quota at 0, so all Bedrock calls failed (which exercised the failover). Mapping and error handling are
  covered by tests with botocore's Stubber and a fake Anthropic client. A quota increase is pending with AWS.
- **The Docker Compose stack has not been run yet.** The development machine has no Docker. The compose and
  Grafana files are validated as YAML/JSON, and every metric the dashboard queries is confirmed to exist on a live
  gateway.
- **No streaming yet:** `stream: true` returns 400.
- **Circuit state is per process**, like Envoy's outlier detection. Rate limits and budgets are shared through Redis.
- **Temperature is not forwarded to Claude**, because current Claude models reject non-default sampling parameters.

## Project layout

```
gateway/
  app.py              FastAPI app: auth, budgets, rate limits, routing, OpenAI-shaped responses
  router.py           retries, backoff, fallback, per-attempt tracing
  circuit.py          circuit breaker
  limits.py           Redis token buckets (Lua) and monthly budgets
  metrics.py          Prometheus metrics and OpenTelemetry setup
  providers/          bedrock (Anthropic SDK + Converse), databricks / openai / ollama (HTTP), test doubles
config/gateway.yaml   providers, routes, teams, prices
bench/                benchmark + live-run scripts and their results
deploy/               docker-compose, Prometheus, Grafana provisioning and dashboard
tests/                42 tests: API behaviour, Lua scripts, circuit breaker, each provider's mapping
```

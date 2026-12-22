# LLM Gateway: fallback routing, budgets and rate limits for every model call

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-OpenAI--compatible-009688?logo=fastapi&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-token%20buckets-DC382D?logo=redis&logoColor=white)
![AWS](https://img.shields.io/badge/AWS-Lambda%20%7C%20DynamoDB%20%7C%20Secrets%20Manager%20%7C%20Bedrock-FF9900?logo=amazonaws&logoColor=white)
![Terraform](https://img.shields.io/badge/Terraform-IaC-7B42BC?logo=terraform&logoColor=white)
![Databricks](https://img.shields.io/badge/Databricks-Foundation%20Model%20APIs-FF3621?logo=databricks&logoColor=white)
![Prometheus](https://img.shields.io/badge/Prometheus%20%2B%20Grafana-metrics-E6522C?logo=prometheus&logoColor=white)
![Tests](https://img.shields.io/badge/tests-79%20passing-brightgreen)

One OpenAI-compatible endpoint that every LLM call in a company goes through. Teams get their own API keys,
monthly budgets and rate limits. Each "model" a client asks for is a **route**: an ordered list of upstream
providers. When one fails, is throttled or is down, the gateway retries, fails over to the next, and stops calling
the broken one with a **circuit breaker**. Answers can be **streamed** (server-sent events, in the OpenAI chunk
format). Every request is metered in Prometheus and traced with OpenTelemetry.

It runs two ways from the same image: as containers with Redis (Docker Compose), or **serverless on AWS**: Lambda
behind a streaming function URL, with rate limits and budgets in **DynamoDB** and team keys in **Secrets Manager**,
all in Terraform.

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

**Serverless on AWS** ([`deploy/terraform`](deploy/terraform)): the same container image, with the
[Lambda Web Adapter](https://github.com/awslabs/aws-lambda-web-adapter) translating Lambda invocations into HTTP.

```mermaid
flowchart LR
    C[Clients] -->|HTTPS, Bearer team key<br/>JSON or streamed SSE| U[Lambda function URL<br/>RESPONSE_STREAM]
    U --> F[Lambda: FastAPI + Web Adapter<br/>same image as Compose]
    F <-->|token buckets: conditional writes<br/>budgets: atomic ADD| D[(DynamoDB<br/>on demand, TTL)]
    F -->|key hashes, re-read every 5 min| S1[Secrets Manager<br/>team keys]
    F -->|at cold start| S2[Secrets Manager<br/>provider credentials]
    F --> B[Bedrock] & DB[Databricks] & A[Claude API]
    F --> CW[CloudWatch Logs]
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

The same limits run on **DynamoDB** ([`gateway/dynamo.py`](gateway/dynamo.py)) for the serverless deployment, chosen
with `store_url: dynamodb://TABLE`. A team's two buckets share one item, so one conditional `PutItem` checks and
charges both, conditioned on the item's version number: if another Lambda instance wrote first, the write fails and
is retried from a fresh read (optimistic concurrency). Budgets use `UpdateItem ADD`, which DynamoDB applies
atomically. Items expire through DynamoDB TTL. In the concurrency test, 8 threads race 80 requests at a 20-request
bucket: exactly 20 are admitted every run, after 29-47 conflicting writes are detected and retried.

**Budgets.** Spend per team per calendar month, computed from each provider's real token counts and a price table
(Bedrock prices from the AWS Price List API, Databricks from its published DBU rates). A team over budget gets
`402 budget_exceeded`. It's a soft limit: requests already in flight can overshoot by their own cost.

**Errors** are OpenAI-shaped (`{"error": {"type", "code", "message"}}`): 401 bad key, 403 route not allowed,
402 over budget, 429 rate limited (with `retry-after`), 502 all upstreams failed (with the attempt list).

**Streaming.** `"stream": true` returns server-sent events in the OpenAI `chat.completion.chunk` format, so the
OpenAI SDKs work unchanged (checked with the official Python client, including `stream_options.include_usage`).
Claude, Databricks/OpenAI and Ollama stream natively; other providers send their answer as one chunk. Retries and
failover apply **until the first chunk arrives**. After that, another model can't take over without repeating text
the client already has, so a mid-answer failure ends the stream with an `error` event and no `finish_reason`
instead of silently switching models. Budgets and token buckets are charged from the upstream's reported usage when
the stream ends, also when the client disconnects. Against the local Gemma 4 on Ollama, the first token arrived
after 2.5 s.

**Team keys.** Locally, key hashes live in the config. Deployed, they come from a Secrets Manager secret that the
gateway re-reads every 5 minutes, so `scripts/new_key.py --team research --secret-arn ...` issues or revokes a key
without a redeploy. If a refresh fails (a malformed edit, throttling) the last good keys stay in force; if the
secret can't be read at startup, the gateway refuses to start rather than run with the public demo keys.

## Failure scenarios

[`tests/test_live.py`](tests/test_live.py) runs real gateway processes, a Redis server they share, and two model
providers over HTTP, then breaks them while requests are in flight. The first run found three problems, now fixed:

| What happens | Before | Now |
|---|---|---|
| One team keeps sending prompts that are too long | Counted as an outage: the model was switched off for every team | Only that team gets an error (400, so clients don't retry); others are unaffected |
| Redis goes down | Raw 500 errors | A clear 503 with `Retry-After`, no money spent, normal again as soon as Redis is back |
| Redis dies while the model is answering | The paid answer was lost | The client gets it; the cost that couldn't be recorded is logged and counted in `gateway_unrecorded_cost_usd_total` |
| Redis accepts connections but never answers | Not tested | 503 after 5 seconds |
| A provider fails and recovers under steady traffic | No failed requests | No failed requests |
| 60 calls at once on two replicas, limit 20 a minute | Limit held | Limit held; another team's calls all pass |
| A budget runs out during a burst | Stops within the calls in flight | Same |
| A user closes the tab mid-answer | Provider told to stop, partial cost charged | Same |

Redis in these tests is fakeredis's engine behind a small single-threaded server, not the real program.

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
pytest                                    # 79 tests, no network or cloud credentials needed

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

## Deploy on AWS (serverless)

```powershell
aws login                       # any AWS credentials
.\scripts\deploy.ps1            # Terraform + Docker: ECR, DynamoDB, 2 secrets, Lambda + function URL
python scripts/new_key.py --team research --secret-arn <keys_secret_arn output> --region us-east-2
.\scripts\destroy.ps1           # remove it all
```

`deploy.ps1` applies in two steps: first the registry, table and secrets, then (after pushing the image, tagged with
the git SHA) the function and its URL. Provider credentials (`ANTHROPIC_API_KEY`, `DATABRICKS_HOST`,
`DATABRICKS_TOKEN`, `ANTHROPIC_ENABLED`, ...) go in the `provider_env_secret_arn` secret as JSON. They are copied
into the environment at cold start, so they never appear in the Lambda configuration or Terraform state.

**Why these services.** A function URL instead of API Gateway, because API Gateway REST APIs buffer responses and
cut integrations at 29 s by default, while a function URL streams and allows 15 minutes. DynamoDB instead of
ElastiCache, because Redis would need a VPC (and a NAT gateway to reach the model APIs) plus an always-on node,
while on-demand DynamoDB costs nothing when idle. The function URL is public; the gateway's own key check, rate
limits and budgets guard it, and `max_concurrency` can cap simultaneous requests.

**Approximate cost** (list prices, us-east-2; not yet measured on a bill): about $0.80 a month idle (two secrets).
Per million requests: about $2.30 of DynamoDB (3 strongly consistent reads and up to 3 writes per request) and
$0.20 of Lambda requests, plus Lambda duration, which dominates because a function is billed while it waits for the
model: a 2-second upstream call at 1 GB is about $33 per million requests (halve it at 512 MB). Model costs are
separate and governed by the team budgets.

## Status and limitations

- **The AWS deployment has not been applied yet.** The Terraform is validated in CI (`terraform validate`), the image
  is built and smoke-tested in CI, and the DynamoDB and Secrets Manager code is tested against moto, but nothing has
  run in a real AWS account, so DynamoDB latency and cold-start time are unmeasured.
- **Bedrock is wired in but unverified end to end.** Claude on Bedrock is not yet enabled for the AWS account behind
  the live run (AWS reports the Anthropic model agreement as unavailable for it), and Nova's quota was 0, so every
  Bedrock call failed (which exercised the failover). Mapping and error handling are covered by tests with
  botocore's Stubber and a fake Anthropic client.
- **The Docker Compose stack has not been run yet.** The compose and Grafana files are validated as YAML/JSON, and
  every metric the dashboard queries is confirmed to exist on a live gateway.
- **Circuit state is per process**, like Envoy's outlier detection, and on Lambda that means per warm instance.
  Rate limits and budgets are shared through Redis or DynamoDB.
- **On Lambda, `/metrics` is per instance** and not scraped; use CloudWatch for the function, or set
  `OTEL_EXPORTER_OTLP_ENDPOINT` to send traces to a collector.
- **Temperature is not forwarded to Claude**, because current Claude models reject non-default sampling parameters.

## Project layout

```
gateway/
  app.py              FastAPI app: auth, budgets, rate limits, routing, OpenAI-shaped responses
  router.py           retries, backoff, fallback (also for streams, up to the first chunk), per-attempt tracing
  circuit.py          circuit breaker
  limits.py           Redis token buckets (Lua) and monthly budgets
  dynamo.py           the same limits and budgets on DynamoDB (optimistic concurrency, atomic ADD, TTL)
  keys.py             team keys from the config or Secrets Manager; provider credentials from Secrets Manager
  metrics.py          Prometheus metrics and OpenTelemetry setup
  providers/          bedrock (Anthropic SDK + Converse), databricks / openai / ollama (HTTP), test doubles
config/gateway.yaml   providers, routes, teams, prices
bench/                benchmark + live-run scripts and their results
deploy/               docker-compose, Prometheus, Grafana provisioning and dashboard
deploy/terraform/     ECR, DynamoDB, Secrets Manager, Lambda + streaming function URL, least-privilege IAM
scripts/              deploy.ps1 / destroy.ps1, new_key.py (issue and revoke keys), make_dashboard.py
tests/                79 tests: API, streaming, Lua scripts, DynamoDB store under concurrency, Secrets Manager keys,
                      circuit breaker, each provider's request/response/stream mapping
.github/workflows/    CI: ruff, pytest, terraform fmt/validate, Docker build + container smoke test
```

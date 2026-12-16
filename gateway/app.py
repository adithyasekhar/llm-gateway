"""FastAPI app: an OpenAI-compatible /v1/chat/completions endpoint in front of every provider.

Run:  GATEWAY_CONFIG=config/gateway.yaml uvicorn --factory gateway.app:create_app
"""
from __future__ import annotations

import hashlib
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from opentelemetry import trace
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, field_validator

from .circuit import CircuitBreaker
from .config import Settings, Team, load_settings
from .limits import BudgetTracker, RateLimiter, estimate_tokens
from .metrics import Metrics, setup_tracing
from .providers import Provider, build_providers
from .router import AllTargetsFailed, Router


class ChatMessage(BaseModel):
    role: Literal["system", "developer", "user", "assistant"]
    content: str

    @field_validator("content", mode="before")
    @classmethod
    def _flatten(cls, v):
        # OpenAI clients may send content as a list of parts; keep the text parts.
        if isinstance(v, list):
            return "".join(p.get("text", "") for p in v if isinstance(p, dict) and p.get("type") == "text")
        return v


class ChatRequest(BaseModel):
    model: str
    messages: list[ChatMessage] = Field(min_length=1)
    max_tokens: int | None = Field(default=None, ge=1, le=32_000)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=32_000)
    temperature: float | None = Field(default=None, ge=0, le=2)
    stream: bool = False


def error(status: int, code: str, message: str, headers: dict | None = None, **extra) -> JSONResponse:
    body = {"error": {"type": code, "code": code, "message": message, **extra}}
    return JSONResponse(body, status_code=status, headers=headers)


def make_redis(url: str):
    if url.startswith("memory://"):
        # In-process Redis with Lua support: same code path as a real Redis, no server needed.
        import fakeredis

        return fakeredis.FakeAsyncRedis(decode_responses=True)
    import redis.asyncio as aioredis

    return aioredis.from_url(url, decode_responses=True)


def create_app(settings: Settings | None = None, providers: dict[str, Provider] | None = None,
               redis=None, breaker: CircuitBreaker | None = None) -> FastAPI:
    settings = settings or load_settings(os.environ.get("GATEWAY_CONFIG", "config/gateway.yaml"))
    setup_tracing()
    metrics = Metrics()
    key_to_team = {h: name for name, team in settings.teams.items() for h in team.key_sha256}
    for name, team in settings.teams.items():
        if team.monthly_budget_usd is not None:
            metrics.budget_limit.labels(name).set(team.monthly_budget_usd)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        r = redis or make_redis(settings.redis_url)
        provs = providers or build_providers(settings.providers)
        br = breaker or CircuitBreaker(settings.circuit.failure_threshold, settings.circuit.cooldown_s)
        app.state.providers = provs
        app.state.breaker = br
        app.state.limiter = RateLimiter(r)
        app.state.budget = BudgetTracker(r)
        app.state.router = Router(settings, provs, br, metrics)
        yield
        for p in provs.values():
            await p.aclose()

    app = FastAPI(title="LLM Gateway", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.metrics = metrics
    tracer = trace.get_tracer("llm-gateway")

    def authenticate(request: Request) -> tuple[str, Team] | None:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            return None
        name = key_to_team.get(hashlib.sha256(header[7:].strip().encode()).hexdigest())
        return (name, settings.teams[name]) if name else None

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok",
                "providers": {n: {"enabled": p.enabled, **({"reason": p.disabled_reason} if not p.enabled else {})}
                              for n, p in app.state.providers.items()},
                "circuits": app.state.breaker.snapshot()}

    @app.get("/metrics")
    async def prometheus_metrics():
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/v1/models")
    async def list_models(request: Request):
        auth = authenticate(request)
        if not auth:
            return error(401, "invalid_api_key", "Missing or unknown API key.")
        _, team = auth
        return {"object": "list", "data": [
            {"id": name, "object": "model", "owned_by": "llm-gateway",
             "targets": [t.key for t in route.targets]}
            for name, route in settings.routes.items() if team.may_use(name)]}

    @app.get("/v1/usage")
    async def usage(request: Request):
        auth = authenticate(request)
        if not auth:
            return error(401, "invalid_api_key", "Missing or unknown API key.")
        name, team = auth
        return {"team": name, "month": app.state.budget.month(),
                "spent_usd": round(await app.state.budget.spent(name), 6),
                "monthly_budget_usd": team.monthly_budget_usd,
                "requests_per_minute": team.requests_per_minute, "tokens_per_minute": team.tokens_per_minute}

    @app.post("/v1/chat/completions")
    async def chat(request: Request, body: ChatRequest):
        t0 = time.perf_counter()
        auth = authenticate(request)
        if not auth:
            metrics.requests.labels("unknown", body.model, "unauthorized").inc()
            return error(401, "invalid_api_key", "Missing or unknown API key.")
        team_name, team = auth

        def done(status: str, response):
            metrics.requests.labels(team_name, body.model, status).inc()
            metrics.request_latency.labels(body.model).observe(time.perf_counter() - t0)
            return response

        with tracer.start_as_current_span("gateway.request", attributes={
                "gateway.team": team_name, "gateway.route": body.model}) as span:
            if body.stream:
                return done("bad_request", error(400, "unsupported", "stream=true is not supported yet."))
            if body.model not in settings.routes:
                return done("bad_request", error(404, "model_not_found", f"Unknown model {body.model!r}. "
                                                 "Use GET /v1/models to list the routes you can use."))
            if not team.may_use(body.model):
                return done("forbidden", error(403, "model_not_allowed",
                                               f"Team {team_name!r} may not use {body.model!r}."))

            budget: BudgetTracker = app.state.budget
            has_budget = team.monthly_budget_usd is not None
            spent = await budget.spent(team_name) if has_budget else 0.0
            if has_budget and spent >= team.monthly_budget_usd:
                return done("budget_exceeded", error(
                    402, "budget_exceeded", f"Team {team_name!r} has used its ${team.monthly_budget_usd:.2f} "
                    f"budget for {budget.month()}.", spent_usd=round(spent, 4)))

            messages = [{"role": "system" if m.role == "developer" else m.role, "content": m.content}
                        for m in body.messages]
            max_tokens = body.max_completion_tokens or body.max_tokens or settings.default_max_tokens
            est = estimate_tokens(messages, max_tokens)
            if est > team.tokens_per_minute:
                return done("bad_request", error(400, "request_too_large",
                                                 f"Request needs ~{est} tokens; team limit is "
                                                 f"{team.tokens_per_minute} per minute."))
            limiter: RateLimiter = app.state.limiter
            d = await limiter.acquire(team_name, team.requests_per_minute, team.tokens_per_minute, est)
            rl_headers = {"x-ratelimit-remaining-requests": str(int(d.requests_left)),
                          "x-ratelimit-remaining-tokens": str(int(d.tokens_left))}
            if not d.allowed:
                return done("rate_limited", error(
                    429, "rate_limit_exceeded", f"Rate limit for team {team_name!r}. Retry in {d.retry_after_s:.1f}s.",
                    headers={**rl_headers, "retry-after": str(max(1, round(d.retry_after_s)))}))

            try:
                result = await app.state.router.complete(body.model, messages, max_tokens=max_tokens,
                                                         temperature=body.temperature)
            except AllTargetsFailed as e:
                await limiter.adjust(team_name, team.tokens_per_minute, -est)  # refund the reservation
                span.set_status(trace.StatusCode.ERROR, "all upstreams failed")
                return done("upstream_failed", error(502, "upstream_unavailable",
                                                     "Every upstream for this route failed.",
                                                     attempts=[a.public() for a in e.attempts]))

            c, target = result.completion, result.target
            price = settings.price(target.provider, target.model)
            cost = (c.input_tokens * price.input_per_mtok + c.output_tokens * price.output_per_mtok) / 1e6
            if cost:
                metrics.budget_spent.labels(team_name).set(await budget.charge(team_name, cost))
            await limiter.adjust(team_name, team.tokens_per_minute, c.input_tokens + c.output_tokens - est)

            metrics.tokens.labels(team_name, target.provider, "input").inc(c.input_tokens)
            metrics.tokens.labels(team_name, target.provider, "output").inc(c.output_tokens)
            metrics.cost.labels(team_name, target.provider).inc(cost)
            if result.fell_back:
                metrics.fallbacks.labels(body.model, target.provider).inc()
            span.set_attributes({"gateway.served_by": target.key, "gateway.cost_usd": cost,
                                 "gateway.fell_back": result.fell_back})

            payload = {
                "id": f"chatcmpl-{uuid.uuid4().hex[:24]}", "object": "chat.completion", "created": int(time.time()),
                "model": body.model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": c.text},
                             "finish_reason": c.finish_reason}],
                "usage": {"prompt_tokens": c.input_tokens, "completion_tokens": c.output_tokens,
                          "total_tokens": c.input_tokens + c.output_tokens},
                "x_gateway": {"served_by": target.key, "fell_back": result.fell_back, "cost_usd": round(cost, 8),
                              "attempts": [a.public() for a in result.attempts]},
            }
            return done("ok", JSONResponse(payload, headers={**rl_headers, "x-gateway-served-by": target.key}))

    return app

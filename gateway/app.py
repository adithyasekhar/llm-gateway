"""FastAPI app: an OpenAI-compatible /v1/chat/completions endpoint in front of every provider.

Run:  GATEWAY_CONFIG=config/gateway.yaml uvicorn --factory gateway.app:create_app
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Literal

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from opentelemetry import trace
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, field_validator
from redis.exceptions import RedisError

from .circuit import CircuitBreaker
from .config import Settings, Team, load_settings
from .dynamo import ConflictError
from .keys import KeyRing, load_env_secret
from .limits import BudgetTracker, RateLimiter, estimate_tokens
from .metrics import Metrics, setup_tracing
from .providers import Provider, build_providers
from .router import AllTargetsFailed, Router

log = logging.getLogger("gateway")
STORE_ERRORS = (RedisError, BotoCoreError, ClientError, ConflictError)  # Redis or DynamoDB can't be used right now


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
    stream_options: dict | None = None


def error(status: int, code: str, message: str, headers: dict | None = None, **extra) -> JSONResponse:
    body = {"error": {"type": code, "code": code, "message": message, **extra}}
    return JSONResponse(body, status_code=status, headers=headers)


def make_store(url: str, redis=None):
    """(rate limiter, budget tracker) for memory://, redis:// or dynamodb:// state."""
    if redis is None and url.startswith("dynamodb://"):
        from .dynamo import DynamoBudgetTracker, DynamoRateLimiter, dynamo_table

        table = dynamo_table(url)
        return DynamoRateLimiter(table), DynamoBudgetTracker(table)
    r = redis or make_redis(url)
    return RateLimiter(r), BudgetTracker(r)


def make_redis(url: str):
    if url.startswith("memory://"):
        # In-process Redis with Lua support: same code path as a real Redis, no server needed.
        import fakeredis

        return fakeredis.FakeAsyncRedis(decode_responses=True)
    import redis.asyncio as aioredis
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff

    # Explicit, because the defaults differ between redis-py versions. Timeouts: a host that stops answering must fail
    # a request, not hang it, and still leave room for a burst of new connections. No retries: a charge that timed out
    # may have been applied, and sending it again would bill the team twice.
    return aioredis.from_url(url, decode_responses=True, socket_connect_timeout=5, socket_timeout=5,
                             retry=Retry(NoBackoff(), 0))


def create_app(settings: Settings | None = None, providers: dict[str, Provider] | None = None,
               redis=None, breaker: CircuitBreaker | None = None, keyring: KeyRing | None = None) -> FastAPI:
    if settings is None:
        load_env_secret()  # provider credentials from Secrets Manager, before ${VAR} expansion reads them
        settings = load_settings(os.environ.get("GATEWAY_CONFIG", "config/gateway.yaml"))
    setup_tracing()
    metrics = Metrics()
    keyring = keyring or KeyRing(settings, secret_arn=os.environ.get("GATEWAY_KEYS_SECRET_ARN") or None)
    for name, team in settings.teams.items():
        if team.monthly_budget_usd is not None:
            metrics.budget_limit.labels(name).set(team.monthly_budget_usd)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await keyring.refresh(force=True)  # fail at startup, not on the first request, if keys can't load
        limiter, budget = make_store(settings.state_store, redis)
        provs = providers or build_providers(settings.providers)
        br = breaker or CircuitBreaker(settings.circuit.failure_threshold, settings.circuit.cooldown_s)
        app.state.providers = provs
        app.state.breaker = br
        app.state.limiter = limiter
        app.state.budget = budget
        app.state.router = Router(settings, provs, br, metrics)
        yield
        for p in provs.values():
            await p.aclose()

    app = FastAPI(title="LLM Gateway", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.metrics = metrics
    tracer = trace.get_tracer("llm-gateway")

    async def store_unavailable(request: Request, exc: Exception):
        """Limits and budgets can't be checked, so refuse rather than spend without a limit."""
        log.error("state store unavailable: %s: %s", type(exc).__name__, exc)
        metrics.store_errors.labels("check").inc()
        return error(503, "state_store_unavailable", "Rate limits and budgets can't be checked right now. "
                     "Retry shortly.", headers={"retry-after": "2"})

    for exc_type in STORE_ERRORS:
        app.add_exception_handler(exc_type, store_unavailable)

    async def authenticate(request: Request) -> tuple[str, Team] | None:
        header = request.headers.get("authorization", "")
        if not header.lower().startswith("bearer "):
            return None
        name = await keyring.team_for(header[7:].strip())
        return (name, settings.teams[name]) if name else None

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok",
                "providers": {n: {"enabled": p.enabled, **({"reason": p.disabled_reason} if not p.enabled else {})}
                              for n, p in app.state.providers.items()},
                "circuits": app.state.breaker.snapshot(),
                "keys": {"source": keyring.source, **({"refresh_error": keyring.last_error} if keyring.last_error
                                                       else {})}}

    @app.get("/metrics")
    async def prometheus_metrics():
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/v1/models")
    async def list_models(request: Request):
        auth = await authenticate(request)
        if not auth:
            return error(401, "invalid_api_key", "Missing or unknown API key.")
        _, team = auth
        return {"object": "list", "data": [
            {"id": name, "object": "model", "owned_by": "llm-gateway",
             "targets": [t.key for t in route.targets]}
            for name, route in settings.routes.items() if team.may_use(name)]}

    @app.get("/v1/usage")
    async def usage(request: Request):
        auth = await authenticate(request)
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
        auth = await authenticate(request)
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
            try:
                d = await limiter.acquire(team_name, team.requests_per_minute, team.tokens_per_minute, est)
            except ConflictError:  # DynamoDB: the team's bucket is too contended right now
                return done("rate_limited", error(429, "rate_limit_exceeded", "Too many concurrent requests for "
                                                  f"team {team_name!r}. Retry shortly.", headers={"retry-after": "1"}))
            rl_headers = {"x-ratelimit-remaining-requests": str(int(d.requests_left)),
                          "x-ratelimit-remaining-tokens": str(int(d.tokens_left))}
            if not d.allowed:
                return done("rate_limited", error(
                    429, "rate_limit_exceeded", f"Rate limit for team {team_name!r}. Retry in {d.retry_after_s:.1f}s.",
                    headers={**rl_headers, "retry-after": str(max(1, round(d.retry_after_s)))}))

            if body.stream:
                return await stream_reply(team_name, team, body, messages, max_tokens, est, rl_headers, t0, span)

            try:
                result = await app.state.router.complete(body.model, messages, max_tokens=max_tokens,
                                                         temperature=body.temperature)
            except AllTargetsFailed as e:
                await correct_tokens(team_name, team, -est)  # refund the reservation
                span.set_status(trace.StatusCode.ERROR, "all upstreams failed")
                return done("rejected" if e.rejected else "upstream_failed", failed(e))

            c, target = result.completion, result.target
            cost = await settle(team_name, team, target, c.input_tokens, c.output_tokens, est)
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

    def failed(e: AllTargetsFailed) -> JSONResponse:
        attempts = [a.public() for a in e.attempts]
        if e.rejected:  # a 4xx, so that clients don't keep retrying a request that can't succeed
            return error(400, "request_rejected", "The models on this route refused the request, for example because "
                         "the prompt is too long. See attempts.", attempts=attempts)
        return error(502, "upstream_unavailable", "Every upstream for this route failed.", attempts=attempts)

    async def correct_tokens(team_name: str, team: Team, delta: int) -> None:
        """Runs after the upstream was called: a store failure here must not cost the client its answer."""
        try:
            await app.state.limiter.adjust(team_name, team.tokens_per_minute, delta)
        except STORE_ERRORS as e:
            metrics.store_errors.labels("adjust").inc()
            log.warning("token bucket of team %s not corrected by %d: %s", team_name, delta, e)

    async def settle(team_name: str, team: Team, target, input_tokens: int, output_tokens: int, est: int) -> float:
        """Charge the budget and correct the token bucket from the estimate to real usage. Returns the cost."""
        price = settings.price(target.provider, target.model)
        cost = (input_tokens * price.input_per_mtok + output_tokens * price.output_per_mtok) / 1e6
        if cost:
            try:
                metrics.budget_spent.labels(team_name).set(await app.state.budget.charge(team_name, cost))
            except STORE_ERRORS as e:
                metrics.store_errors.labels("charge").inc()
                metrics.unrecorded_cost.labels(team_name).inc(cost)
                log.error("cost not recorded: team=%s usd=%.8f: %s", team_name, cost, e)
        await correct_tokens(team_name, team, input_tokens + output_tokens - est)
        metrics.tokens.labels(team_name, target.provider, "input").inc(input_tokens)
        metrics.tokens.labels(team_name, target.provider, "output").inc(output_tokens)
        metrics.cost.labels(team_name, target.provider).inc(cost)
        return cost

    async def stream_reply(team_name, team, body, messages, max_tokens, est, rl_headers, t0, span):
        """Server-sent events in the OpenAI chunk format. Failover happens before the response starts; a failure
        after the first token ends the stream with an error event (the text already sent can't be retracted)."""
        def finish(status: str):
            metrics.requests.labels(team_name, body.model, status).inc()
            metrics.request_latency.labels(body.model).observe(time.perf_counter() - t0)

        try:
            start = await app.state.router.start_stream(body.model, messages, max_tokens=max_tokens,
                                                        temperature=body.temperature)
        except AllTargetsFailed as e:
            await correct_tokens(team_name, team, -est)
            span.set_status(trace.StatusCode.ERROR, "all upstreams failed")
            finish("rejected" if e.rejected else "upstream_failed")
            return failed(e)
        target = start.target
        if start.fell_back:
            metrics.fallbacks.labels(body.model, target.provider).inc()
        span.set_attributes({"gateway.served_by": target.key, "gateway.fell_back": start.fell_back,
                             "gateway.stream": True})
        include_usage = bool((body.stream_options or {}).get("include_usage"))
        cid, created = f"chatcmpl-{uuid.uuid4().hex[:24]}", int(time.time())

        def sse(delta: dict | None = None, finish_reason=None, **extra) -> str:
            chunk = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": body.model,
                     "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                     **extra}
            return f"data: {json.dumps(chunk)}\n\n"

        async def events():
            sent: list[str] = []
            final, status = None, "ok"
            try:
                yield sse({"role": "assistant", "content": ""})
                chunk = start.first
                while not chunk.done:
                    if chunk.text:
                        sent.append(chunk.text)
                        yield sse({"content": chunk.text})
                    chunk = await asyncio.wait_for(start.rest.__anext__(), target.timeout_s)
                final = chunk
            except StopAsyncIteration:
                pass  # upstream ended without a usage chunk; usage is estimated below
            except (asyncio.CancelledError, GeneratorExit):
                status = "client_disconnected"
                raise
            except Exception as e:  # noqa: BLE001 - upstream died mid-answer
                status = "upstream_failed_mid_stream"
                app.state.breaker.failure(target.key)
                metrics.upstream_attempts.labels(target.provider, target.model, "error_mid_stream").inc()
                err = {"type": "upstream_error", "code": "upstream_error",
                       "message": f"Upstream failed after the answer started: {str(e)[:200]}"}
                yield f"data: {json.dumps({'error': err})}\n\n"
            finally:
                await start.rest.aclose()
                # Real usage when the upstream reported it, otherwise ~4 characters per token.
                in_tok = final.input_tokens if final and final.input_tokens else \
                    sum(len(m["content"]) for m in messages) // 4
                out_tok = final.output_tokens if final and final.output_tokens else len("".join(sent)) // 4
                cost = await asyncio.shield(settle(team_name, team, target, in_tok, out_tok, est))
                finish(status)
            gw = {"served_by": target.key, "fell_back": start.fell_back, "cost_usd": round(cost, 8),
                  "attempts": [a.public() for a in start.attempts]}
            if final is not None:
                yield sse({}, final.finish_reason or "stop", x_gateway=gw)
                if include_usage:
                    yield sse(None, usage={"prompt_tokens": in_tok, "completion_tokens": out_tok,
                                           "total_tokens": in_tok + out_tok})
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream", headers={
            **rl_headers, "cache-control": "no-cache", "x-accel-buffering": "no",
            "x-gateway-served-by": target.key, "x-gateway-fell-back": str(start.fell_back).lower()})

    return app

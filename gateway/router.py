"""Fallback routing: try each target of a route in order, with retries, backoff and circuit breaking."""
from __future__ import annotations

import asyncio
import random
import time
from dataclasses import asdict, dataclass
from typing import AsyncIterator

from opentelemetry import trace

from .circuit import CircuitBreaker
from .config import Settings, Target
from .metrics import Metrics
from .providers import Completion, Provider, ProviderError
from .providers.base import StreamChunk


@dataclass
class Attempt:
    provider: str
    model: str
    outcome: str  # ok | error | skipped_disabled | skipped_open_circuit
    latency_ms: float = 0.0
    error: str | None = None

    def public(self) -> dict:
        d = asdict(self)
        d["latency_ms"] = round(d["latency_ms"], 1)
        return d


@dataclass
class RouteResult:
    completion: Completion
    target: Target
    attempts: list[Attempt]

    @property
    def fell_back(self) -> bool:
        return any(a.outcome != "ok" for a in self.attempts)


@dataclass
class StreamStart:
    first: StreamChunk
    rest: AsyncIterator[StreamChunk]
    target: Target
    attempts: list[Attempt]

    @property
    def fell_back(self) -> bool:
        return any(a.outcome != "ok" for a in self.attempts)


class AllTargetsFailed(Exception):
    """`rejected`: every target that was asked refused the request itself, so sending it again won't help."""

    def __init__(self, attempts: list[Attempt], rejected: bool = False):
        super().__init__("all upstream targets failed")
        self.attempts, self.rejected = attempts, rejected


class Router:
    def __init__(self, settings: Settings, providers: dict[str, Provider], breaker: CircuitBreaker,
                 metrics: Metrics, sleep=asyncio.sleep):
        self.settings = settings
        self.providers = providers
        self.breaker = breaker
        self.metrics = metrics
        self._sleep = sleep
        self._tracer = trace.get_tracer("llm-gateway")

    def _record(self, attempts: list[Attempt], a: Attempt) -> None:
        attempts.append(a)
        self.metrics.upstream_attempts.labels(a.provider, a.model, a.outcome).inc()
        if a.outcome in ("ok", "error"):
            self.metrics.upstream_latency.labels(a.provider).observe(a.latency_ms / 1000)
        self.metrics.set_circuit(f"{a.provider}/{a.model}", self.breaker.state(f"{a.provider}/{a.model}"))

    async def _first_success(self, route_name: str, call, on_ok=None):
        """Try each target of the route in order, with retries, backoff and the circuit breaker, until
        `call(provider, target)` returns. Returns (value, target, attempts)."""
        route = self.settings.routes[route_name]
        attempts: list[Attempt] = []
        faults: list[bool] = []
        for target in route.targets:
            provider = self.providers[target.provider]
            if not provider.enabled:
                self._record(attempts, Attempt(target.provider, target.model, "skipped_disabled",
                                               error=provider.disabled_reason))
                continue
            if not self.breaker.allow(target.key):
                self._record(attempts, Attempt(target.provider, target.model, "skipped_open_circuit"))
                continue
            for i in range(route.retries + 1):
                t0 = time.perf_counter()
                with self._tracer.start_as_current_span("upstream.attempt", attributes={
                        "gen_ai.system": target.provider, "gen_ai.request.model": target.model,
                        "gateway.attempt": i + 1}) as span:
                    try:
                        value = await asyncio.wait_for(call(provider, target), target.timeout_s + 1.0)
                    except ProviderError as e:
                        err = e
                    except asyncio.TimeoutError:
                        err = ProviderError(f"{target.provider} timed out after {target.timeout_s}s", retryable=True)
                    except asyncio.CancelledError:
                        self.breaker.release(target.key)
                        raise
                    except Exception as e:  # noqa: BLE001 - a provider bug must not take the gateway down
                        err = ProviderError(f"{target.provider} {type(e).__name__}: {e}", retryable=False)
                    else:
                        self.breaker.success(target.key)
                        if on_ok:
                            span.set_attributes(on_ok(value))
                        self._record(attempts, Attempt(target.provider, target.model, "ok",
                                                       (time.perf_counter() - t0) * 1000))
                        return value, target, attempts
                    span.set_status(trace.StatusCode.ERROR, str(err)[:200])
                faults.append(err.caller_fault)
                if err.caller_fault:  # not an outage: one team's bad prompts must not switch the model off for all
                    self.breaker.release(target.key)
                else:
                    self.breaker.failure(target.key)
                self._record(attempts, Attempt(target.provider, target.model, "error",
                                               (time.perf_counter() - t0) * 1000, str(err)[:300]))
                if not err.retryable or i == route.retries or self.breaker.state(target.key) != "closed":
                    break
                # Exponential backoff with jitter before retrying the same target.
                await self._sleep(self.settings.backoff_base_s * (2 ** i) * random.uniform(0.5, 1.5))
        raise AllTargetsFailed(attempts, rejected=bool(faults) and all(faults))

    async def complete(self, route_name: str, messages: list[dict], *, max_tokens: int,
                       temperature: float | None) -> RouteResult:
        def call(provider, target):
            return provider.complete(target.model, messages, max_tokens=max_tokens, temperature=temperature,
                                     timeout=target.timeout_s)

        c, target, attempts = await self._first_success(
            route_name, call, on_ok=lambda c: {"gen_ai.usage.input_tokens": c.input_tokens,
                                               "gen_ai.usage.output_tokens": c.output_tokens})
        return RouteResult(c, target, attempts)

    async def start_stream(self, route_name: str, messages: list[dict], *, max_tokens: int,
                           temperature: float | None) -> StreamStart:
        """Open a stream on the first target that produces a first chunk. Retries and failover apply only up to
        that point: once text has reached the client, another model can't take over without repeating it."""
        async def call(provider, target):
            gen = provider.stream(target.model, messages, max_tokens=max_tokens, temperature=temperature,
                                  timeout=target.timeout_s)
            try:
                first = await gen.__anext__()
            except StopAsyncIteration:
                raise ProviderError(f"{target.provider} returned an empty stream", retryable=False) from None
            except BaseException:
                await gen.aclose()
                raise
            return first, gen

        (first, gen), target, attempts = await self._first_success(route_name, call)
        return StreamStart(first, gen, target, attempts)

"""Test doubles used by the tests and the benchmarks: an instant echo model and a fault injector."""
from __future__ import annotations

import asyncio
import random

from .base import Completion, Provider, ProviderError, StreamChunk


class EchoProvider(Provider):
    """Answers instantly with the last user message. Measures the gateway's own overhead."""

    def __init__(self, name: str, **_):
        self.name = name

    async def complete(self, model, messages, *, max_tokens, temperature, timeout):
        last = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        words = last.split()
        return Completion(text=" ".join(words[:max_tokens]),
                          input_tokens=sum(len(m["content"].split()) for m in messages),
                          output_tokens=min(len(words), max_tokens))

    async def stream(self, model, messages, *, max_tokens, temperature, timeout):
        c = await self.complete(model, messages, max_tokens=max_tokens, temperature=temperature, timeout=timeout)
        for i, word in enumerate(c.text.split()):
            yield StreamChunk(text=word if i == 0 else " " + word)
        yield StreamChunk(done=True, input_tokens=c.input_tokens, output_tokens=c.output_tokens)


class ChaosProvider(Provider):
    """Wraps another provider and injects failures.

    mode="error": fails fast with a 503 (retryable).
    mode="timeout": hangs until the caller's timeout, like an overloaded upstream.
    """

    def __init__(self, name: str, inner: Provider, error_rate: float = 0.0, mode: str = "error",
                 latency_ms: float = 0.0, seed: int | None = None, **_):
        self.name = name
        self.inner = inner
        self.error_rate = error_rate
        self.mode = mode
        self.latency_ms = latency_ms
        self._rng = random.Random(seed)

    async def _maybe_fail(self, timeout):
        if self.latency_ms:
            await asyncio.sleep(self.latency_ms / 1000)
        if self._rng.random() < self.error_rate:
            if self.mode == "timeout":
                await asyncio.sleep(timeout)
                raise ProviderError(f"{self.name} timed out after {timeout}s (injected)", retryable=True)
            raise ProviderError(f"{self.name} HTTP 503 (injected)", retryable=True, status=503)

    async def complete(self, model, messages, *, max_tokens, temperature, timeout):
        await self._maybe_fail(timeout)
        return await self.inner.complete(model, messages, max_tokens=max_tokens, temperature=temperature,
                                         timeout=timeout)

    async def stream(self, model, messages, *, max_tokens, temperature, timeout):
        await self._maybe_fail(timeout)  # faults land before the first token, where failover still works
        async for chunk in self.inner.stream(model, messages, max_tokens=max_tokens, temperature=temperature,
                                             timeout=timeout):
            yield chunk

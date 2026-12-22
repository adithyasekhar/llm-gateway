"""Provider interface shared by every upstream (Bedrock, Databricks, Ollama, Anthropic, OpenAI, test doubles)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator

# HTTP statuses worth retrying on the same upstream: timeouts, conflicts, throttling, server errors.
RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}


@dataclass
class Completion:
    text: str
    input_tokens: int
    output_tokens: int
    finish_reason: str = "stop"


@dataclass
class StreamChunk:
    """One piece of a streamed answer. The last chunk has done=True and carries usage and finish_reason."""
    text: str = ""
    done: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    finish_reason: str | None = None


class ProviderError(Exception):
    """An upstream call failed.

    retryable=True means the same upstream may succeed if asked again (timeout, 429, 5xx).
    retryable=False means asking it again is pointless (bad credentials, no access, unknown model),
    so the router moves straight on to the next target.
    """

    def __init__(self, message: str, *, retryable: bool, status: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status

    @property
    def caller_fault(self) -> bool:
        """The upstream is fine; it refused this particular request (a prompt that doesn't fit, a bad parameter)."""
        return self.status in (400, 413, 422)


def http_error(provider: str, status: int, body: str) -> ProviderError:
    return ProviderError(f"{provider} HTTP {status}: {body[:200]}", retryable=status in RETRYABLE_STATUS,
                         status=status)


class Provider:
    """Base class. Subclasses implement complete() and may set enabled=False with a reason."""

    name: str = "provider"
    enabled: bool = True
    disabled_reason: str = ""

    async def complete(self, model: str, messages: list[dict], *, max_tokens: int,
                       temperature: float | None, timeout: float) -> Completion:
        raise NotImplementedError

    async def stream(self, model: str, messages: list[dict], *, max_tokens: int, temperature: float | None,
                     timeout: float) -> AsyncIterator[StreamChunk]:
        """Default for providers without native streaming: the whole answer as one chunk."""
        c = await self.complete(model, messages, max_tokens=max_tokens, temperature=temperature, timeout=timeout)
        if c.text:
            yield StreamChunk(text=c.text)
        yield StreamChunk(done=True, input_tokens=c.input_tokens, output_tokens=c.output_tokens,
                          finish_reason=c.finish_reason)

    async def aclose(self) -> None:
        return None

    def disable(self, reason: str) -> None:
        self.enabled = False
        self.disabled_reason = reason


def split_system(messages: list[dict]) -> tuple[str, list[dict]]:
    """Pull system messages out, for APIs that take the system prompt as a separate field."""
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    return system, [m for m in messages if m["role"] != "system"]

"""Providers reached over plain HTTP: Ollama (local), Databricks Foundation Model APIs, OpenAI-compatible APIs."""
from __future__ import annotations

import asyncio
import json
import os
from typing import Callable

import httpx

from .base import Completion, Provider, ProviderError, StreamChunk, http_error


async def _post(provider: str, client: httpx.AsyncClient, url: str, *, json: dict, headers: dict | None,
                timeout: float) -> dict:
    try:
        r = await client.post(url, json=json, headers=headers, timeout=timeout)
    except httpx.TimeoutException as e:
        raise ProviderError(f"{provider} timed out after {timeout}s", retryable=True) from e
    except httpx.TransportError as e:
        raise ProviderError(f"{provider} unreachable: {type(e).__name__}", retryable=True) from e
    if r.status_code != 200:
        raise http_error(provider, r.status_code, r.text)
    return r.json()


async def _stream_lines(provider: str, client: httpx.AsyncClient, url: str, *, json: dict, headers: dict | None,
                        timeout: float):
    """POST and yield the response body line by line, mapping transport and HTTP errors to ProviderError."""
    try:
        async with client.stream("POST", url, json=json, headers=headers, timeout=timeout) as r:
            if r.status_code != 200:
                raise http_error(provider, r.status_code, (await r.aread()).decode(errors="replace"))
            async for line in r.aiter_lines():
                if line.strip():
                    yield line
    except httpx.TimeoutException as e:
        raise ProviderError(f"{provider} timed out after {timeout}s", retryable=True) from e
    except httpx.TransportError as e:
        raise ProviderError(f"{provider} unreachable: {type(e).__name__}", retryable=True) from e


class OllamaProvider(Provider):
    """Local models through Ollama's /api/chat."""

    def __init__(self, name: str, base_url: str = "http://localhost:11434", client: httpx.AsyncClient | None = None):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient()

    async def complete(self, model, messages, *, max_tokens, temperature, timeout):
        options: dict = {"num_predict": max_tokens}
        if temperature is not None:
            options["temperature"] = temperature
        d = await _post(self.name, self._client, f"{self.base_url}/api/chat", headers=None, timeout=timeout,
                        json={"model": model, "messages": messages, "stream": False, "options": options})
        return Completion(text=d["message"]["content"], input_tokens=d.get("prompt_eval_count", 0),
                          output_tokens=d.get("eval_count", 0),
                          finish_reason="length" if d.get("done_reason") == "length" else "stop")

    async def stream(self, model, messages, *, max_tokens, temperature, timeout):
        options: dict = {"num_predict": max_tokens}
        if temperature is not None:
            options["temperature"] = temperature
        body = {"model": model, "messages": messages, "stream": True, "options": options}
        async for line in _stream_lines(self.name, self._client, f"{self.base_url}/api/chat", json=body,
                                        headers=None, timeout=timeout):
            d = json.loads(line)  # Ollama streams newline-delimited JSON
            if d.get("message", {}).get("content"):
                yield StreamChunk(text=d["message"]["content"])
            if d.get("done"):
                yield StreamChunk(done=True, input_tokens=d.get("prompt_eval_count", 0),
                                  output_tokens=d.get("eval_count", 0),
                                  finish_reason="length" if d.get("done_reason") == "length" else "stop")
                return

    async def aclose(self):
        await self._client.aclose()


def _message_text(content) -> str:
    """OpenAI-style content is usually a string; some models (e.g. GPT-OSS on Databricks) return a list of
    parts that includes reasoning. Keep only the answer text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


class OpenAICompatProvider(Provider):
    """Any /chat/completions API: OpenAI itself, and Databricks model serving, which exposes the same shape."""

    def __init__(self, name: str, base_url: str, auth_headers: Callable[[], dict],
                 client: httpx.AsyncClient | None = None):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self._auth_headers = auth_headers
        self._client = client or httpx.AsyncClient()

    async def complete(self, model, messages, *, max_tokens, temperature, timeout):
        body: dict = {"model": model, "messages": messages, "max_tokens": max_tokens}
        if temperature is not None:
            body["temperature"] = temperature
        # Databricks OAuth may refresh its token here, which is blocking I/O.
        headers = await asyncio.to_thread(self._auth_headers)
        d = await _post(self.name, self._client, f"{self.base_url}/chat/completions", json=body,
                        headers=headers, timeout=timeout)
        choice = d["choices"][0]
        usage = d.get("usage") or {}
        return Completion(text=_message_text(choice["message"].get("content")),
                          input_tokens=usage.get("prompt_tokens", 0), output_tokens=usage.get("completion_tokens", 0),
                          finish_reason=choice.get("finish_reason") or "stop")

    async def stream(self, model, messages, *, max_tokens, temperature, timeout):
        body: dict = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": True,
                      "stream_options": {"include_usage": True}}
        if temperature is not None:
            body["temperature"] = temperature
        headers = await asyncio.to_thread(self._auth_headers)
        usage: dict = {}
        finish = None
        async for line in _stream_lines(self.name, self._client, f"{self.base_url}/chat/completions", json=body,
                                        headers=headers, timeout=timeout):
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            d = json.loads(data)
            usage = d.get("usage") or usage
            for choice in d.get("choices") or []:
                text = _message_text((choice.get("delta") or {}).get("content"))
                if text:
                    yield StreamChunk(text=text)
                finish = choice.get("finish_reason") or finish
        yield StreamChunk(done=True, input_tokens=usage.get("prompt_tokens", 0),
                          output_tokens=usage.get("completion_tokens", 0), finish_reason=finish or "stop")

    async def aclose(self):
        await self._client.aclose()


def openai_provider(name: str, base_url: str = "https://api.openai.com/v1", api_key_env: str = "OPENAI_API_KEY",
                    **_) -> Provider:
    key = os.environ.get(api_key_env, "")
    p = OpenAICompatProvider(name, base_url, lambda: {"Authorization": f"Bearer {key}"})
    if not key:
        p.disable(f"{api_key_env} is not set")
    return p


def databricks_provider(name: str, profile: str | None = None, **_) -> Provider:
    """Databricks Foundation Model APIs. Credentials come from the Databricks SDK's unified auth: a CLI profile
    (`databricks auth login`) on a laptop, or DATABRICKS_HOST plus a token or service principal in a container.
    When DATABRICKS_HOST is set, the profile is ignored."""
    if os.environ.get("DATABRICKS_HOST"):
        profile = None  # explicit environment credentials (a container, Lambda) win over a laptop CLI profile
    try:
        from databricks.sdk.core import Config
        cfg = Config(profile=profile) if profile else Config()
        cfg.authenticate()  # fail fast at startup if the credentials don't work
    except Exception as e:  # noqa: BLE001 - any auth/config problem just disables this provider
        p = OpenAICompatProvider(name, "http://databricks.invalid", dict)
        p.disable(f"Databricks auth unavailable: {type(e).__name__}")
        return p
    return OpenAICompatProvider(name, f"{cfg.host}/serving-endpoints", cfg.authenticate)

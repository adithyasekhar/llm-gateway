"""Providers reached over plain HTTP: Ollama (local), Databricks Foundation Model APIs, OpenAI-compatible APIs."""
from __future__ import annotations

import asyncio
import os
from typing import Callable

import httpx

from .base import Completion, Provider, ProviderError, http_error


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
    (`databricks auth login`) on a laptop, or DATABRICKS_HOST plus a token or service principal in a container."""
    try:
        from databricks.sdk.core import Config
        cfg = Config(profile=profile) if profile else Config()
        cfg.authenticate()  # fail fast at startup if the credentials don't work
    except Exception as e:  # noqa: BLE001 - any auth/config problem just disables this provider
        p = OpenAICompatProvider(name, "http://databricks.invalid", dict)
        p.disable(f"Databricks auth unavailable: {type(e).__name__}")
        return p
    return OpenAICompatProvider(name, f"{cfg.host}/serving-endpoints", cfg.authenticate)

"""Amazon Bedrock: Claude through the official Anthropic SDK's Bedrock client, other models through Converse."""
from __future__ import annotations

import asyncio

from .base import RETRYABLE_STATUS, Completion, Provider, ProviderError, StreamChunk, split_system

BEDROCK_RETRYABLE = {"ThrottlingException", "ServiceUnavailableException", "InternalServerException",
                     "ModelNotReadyException", "ModelTimeoutException", "ServiceQuotaExceededException"}
STOP_REASONS = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "refusal": "content_filter"}


class AnthropicMessagesProvider(Provider):
    """Claude via the Messages API, with any official Anthropic SDK async client: AsyncAnthropic (Claude API)
    or AsyncAnthropicBedrockMantle (Claude on Amazon Bedrock).

    The client is built with max_retries=0 because retries and failover are the gateway's job. Temperature is
    not forwarded: current Claude models reject non-default sampling parameters.
    """

    def __init__(self, name: str, client):
        self.name = name
        self._client = client

    @staticmethod
    def _kwargs(model, messages, max_tokens) -> dict:
        system, msgs = split_system(messages)
        kwargs: dict = {"model": model, "max_tokens": max_tokens, "messages": msgs}
        if system:
            kwargs["system"] = system
        return kwargs

    def _error(self, e: Exception, timeout: float) -> ProviderError | None:
        import anthropic

        if isinstance(e, anthropic.RateLimitError):
            return ProviderError(f"{self.name} rate limited", retryable=True, status=429)
        if isinstance(e, anthropic.APIStatusError):
            return ProviderError(f"{self.name} HTTP {e.status_code}: {str(e)[:200]}",
                                 retryable=e.status_code in RETRYABLE_STATUS, status=e.status_code)
        if isinstance(e, anthropic.APITimeoutError):
            return ProviderError(f"{self.name} timed out after {timeout}s", retryable=True)
        if isinstance(e, anthropic.APIConnectionError):
            return ProviderError(f"{self.name} unreachable", retryable=True)
        return None

    async def complete(self, model, messages, *, max_tokens, temperature, timeout):
        try:
            resp = await self._client.with_options(timeout=timeout).messages.create(
                **self._kwargs(model, messages, max_tokens))
        except Exception as e:
            mapped = self._error(e, timeout)
            if mapped is None:
                raise
            raise mapped from e
        text = "".join(b.text for b in resp.content if b.type == "text")
        return Completion(text=text, input_tokens=resp.usage.input_tokens, output_tokens=resp.usage.output_tokens,
                          finish_reason=STOP_REASONS.get(resp.stop_reason, "stop"))

    async def stream(self, model, messages, *, max_tokens, temperature, timeout):
        try:
            async with self._client.with_options(timeout=timeout).messages.stream(
                    **self._kwargs(model, messages, max_tokens)) as s:
                async for text in s.text_stream:
                    yield StreamChunk(text=text)
                final = await s.get_final_message()
        except Exception as e:
            mapped = self._error(e, timeout)
            if mapped is None:
                raise
            raise mapped from e
        yield StreamChunk(done=True, input_tokens=final.usage.input_tokens, output_tokens=final.usage.output_tokens,
                          finish_reason=STOP_REASONS.get(final.stop_reason, "stop"))

    async def aclose(self):
        await self._client.close()


def anthropic_provider(name: str, **_) -> Provider:
    from anthropic import AsyncAnthropic

    try:
        return AnthropicMessagesProvider(name, AsyncAnthropic(max_retries=0))
    except Exception as e:  # noqa: BLE001 - e.g. no credentials configured
        p = Provider()
        p.name = name
        p.disable(f"Anthropic client unavailable: {type(e).__name__}")
        return p


def bedrock_anthropic_provider(name: str, region: str = "us-east-2", **_) -> Provider:
    from anthropic import AsyncAnthropicBedrockMantle

    try:
        return AnthropicMessagesProvider(name, AsyncAnthropicBedrockMantle(aws_region=region, max_retries=0))
    except Exception as e:  # noqa: BLE001 - e.g. no AWS credentials
        p = Provider()
        p.name = name
        p.disable(f"Bedrock client unavailable: {type(e).__name__}")
        return p


class BedrockConverseProvider(Provider):
    """Non-Anthropic Bedrock models (Amazon Nova, Llama, Mistral...) through the Converse API."""

    def __init__(self, name: str, region: str = "us-east-2", client=None):
        self.name = name
        if client is None:
            import boto3
            from botocore.config import Config

            client = boto3.client("bedrock-runtime", region_name=region,
                                  config=Config(retries={"max_attempts": 1}, connect_timeout=5, read_timeout=120))
        self._client = client

    async def complete(self, model, messages, *, max_tokens, temperature, timeout):
        from botocore.exceptions import (
            BotoCoreError,
            ClientError,
            ConnectTimeoutError,
            EndpointConnectionError,
            ReadTimeoutError,
        )

        system, msgs = split_system(messages)
        kwargs: dict = {"modelId": model,
                        "messages": [{"role": m["role"], "content": [{"text": m["content"]}]} for m in msgs],
                        "inferenceConfig": {"maxTokens": max_tokens}}
        if temperature is not None:
            kwargs["inferenceConfig"]["temperature"] = temperature
        if system:
            kwargs["system"] = [{"text": system}]
        try:
            r = await asyncio.wait_for(asyncio.to_thread(self._client.converse, **kwargs), timeout)
        except asyncio.TimeoutError as e:
            raise ProviderError(f"{self.name} timed out after {timeout}s", retryable=True) from e
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "ClientError")
            raise ProviderError(f"{self.name} {code}: {e.response.get('Error', {}).get('Message', '')[:160]}",
                                retryable=code in BEDROCK_RETRYABLE,
                                status=e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")) from e
        except (EndpointConnectionError, ConnectTimeoutError, ReadTimeoutError) as e:
            raise ProviderError(f"{self.name} unreachable: {type(e).__name__}", retryable=True) from e
        except BotoCoreError as e:  # e.g. NoCredentialsError
            raise ProviderError(f"{self.name} {type(e).__name__}", retryable=False) from e
        text = "".join(c.get("text", "") for c in r["output"]["message"]["content"])
        usage = r.get("usage", {})
        return Completion(text=text, input_tokens=usage.get("inputTokens", 0), output_tokens=usage.get("outputTokens", 0),
                          finish_reason="length" if r.get("stopReason") == "max_tokens" else "stop")

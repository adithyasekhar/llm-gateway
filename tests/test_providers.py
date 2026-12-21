"""Each provider adapter maps requests, responses and errors correctly (no network: mocked transports)."""
import json
from types import SimpleNamespace

import anthropic
import boto3
import httpx
import pytest
from botocore.stub import Stubber

from gateway.config import expand_env
from gateway.providers import build_providers
from gateway.providers.aws import AnthropicMessagesProvider, BedrockConverseProvider
from gateway.providers.base import ProviderError
from gateway.providers.http_providers import OllamaProvider, OpenAICompatProvider
from gateway.providers.mock import ChaosProvider, EchoProvider

MSGS = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]


def mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_ollama_request_and_response_mapping():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"message": {"content": "hello"}, "prompt_eval_count": 7,
                                         "eval_count": 3, "done_reason": "length"})

    c = await OllamaProvider("ollama", client=mock_client(handler)).complete(
        "gemma4", MSGS, max_tokens=3, temperature=0.2, timeout=5)
    assert seen["options"] == {"num_predict": 3, "temperature": 0.2} and seen["stream"] is False
    assert (c.text, c.input_tokens, c.output_tokens, c.finish_reason) == ("hello", 7, 3, "length")


@pytest.mark.parametrize("status,retryable", [(404, False), (503, True), (429, True), (401, False)])
async def test_http_errors_are_classified(status, retryable):
    p = OllamaProvider("ollama", client=mock_client(lambda req: httpx.Response(status, text="x")))
    with pytest.raises(ProviderError) as e:
        await p.complete("m", MSGS, max_tokens=5, temperature=None, timeout=5)
    assert e.value.retryable is retryable and e.value.status == status


async def test_connection_failure_is_retryable():
    def handler(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(ProviderError) as e:
        await OllamaProvider("ollama", client=mock_client(handler)).complete(
            "m", MSGS, max_tokens=5, temperature=None, timeout=5)
    assert e.value.retryable


async def test_openai_compatible_handles_list_content_and_auth():
    seen = {}

    def handler(req):
        seen["auth"] = req.headers["authorization"]
        seen["url"] = str(req.url)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": [{"type": "reasoning", "summary": []},
                                                 {"type": "text", "text": "answer"}]},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4}})

    p = OpenAICompatProvider("databricks", "https://ws.example/serving-endpoints",
                             lambda: {"Authorization": "Bearer t0k"}, client=mock_client(handler))
    c = await p.complete("databricks-gpt-oss-120b", MSGS, max_tokens=50, temperature=None, timeout=5)
    assert c.text == "answer" and (c.input_tokens, c.output_tokens) == (12, 4)
    assert seen == {"auth": "Bearer t0k", "url": "https://ws.example/serving-endpoints/chat/completions"}


def _bedrock(stub_fn):
    client = boto3.client("bedrock-runtime", region_name="us-east-2", aws_access_key_id="x",
                          aws_secret_access_key="x")
    stub = Stubber(client)
    stub_fn(stub)
    stub.activate()
    return BedrockConverseProvider("bedrock", client=client)


async def test_bedrock_converse_mapping():
    expected = {"modelId": "us.amazon.nova-micro-v1:0",
                "messages": [{"role": "user", "content": [{"text": "hi"}]}],
                "system": [{"text": "be brief"}], "inferenceConfig": {"maxTokens": 20}}
    resp = {"output": {"message": {"role": "assistant", "content": [{"text": "yo"}]}}, "stopReason": "end_turn",
            "usage": {"inputTokens": 9, "outputTokens": 1, "totalTokens": 10}, "metrics": {"latencyMs": 5}}
    p = _bedrock(lambda s: s.add_response("converse", resp, expected))
    c = await p.complete("us.amazon.nova-micro-v1:0", MSGS, max_tokens=20, temperature=None, timeout=5)
    assert (c.text, c.input_tokens, c.output_tokens) == ("yo", 9, 1)


@pytest.mark.parametrize("code,retryable", [("ThrottlingException", True), ("AccessDeniedException", False),
                                            ("ValidationException", False)])
async def test_bedrock_errors_are_classified(code, retryable):
    p = _bedrock(lambda s: s.add_client_error("converse", service_error_code=code, http_status_code=400))
    with pytest.raises(ProviderError) as e:
        await p.complete("m", MSGS, max_tokens=5, temperature=None, timeout=5)
    assert e.value.retryable is retryable and code in str(e.value)


class FakeMessages:
    def __init__(self, result):
        self.result, self.kwargs = result, None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeAnthropic:
    def __init__(self, result):
        self.messages = FakeMessages(result)

    def with_options(self, **_):
        return self


async def test_anthropic_provider_maps_system_and_keeps_only_text_blocks():
    resp = SimpleNamespace(content=[SimpleNamespace(type="thinking", thinking=""),
                                    SimpleNamespace(type="text", text="hi there")],
                           usage=SimpleNamespace(input_tokens=11, output_tokens=6), stop_reason="end_turn")
    fake = FakeAnthropic(resp)
    c = await AnthropicMessagesProvider("bedrock-claude", fake).complete(
        "anthropic.claude-haiku-5-5", MSGS, max_tokens=100, temperature=0.7, timeout=5)
    assert c.text == "hi there" and (c.input_tokens, c.output_tokens) == (11, 6)
    assert fake.messages.kwargs == {"model": "anthropic.claude-haiku-5-5", "max_tokens": 100, "system": "be brief",
                                    "messages": [{"role": "user", "content": "hi"}]}  # no temperature


@pytest.mark.parametrize("status,retryable", [(403, False), (404, False), (429, True), (529, True)])
async def test_anthropic_errors_are_classified(status, retryable):
    req = httpx.Request("POST", "https://api.example/v1/messages")
    err = anthropic.APIStatusError("boom", response=httpx.Response(status, request=req), body=None)
    if status == 429:
        err = anthropic.RateLimitError("slow down", response=httpx.Response(429, request=req), body=None)
    with pytest.raises(ProviderError) as e:
        await AnthropicMessagesProvider("anthropic", FakeAnthropic(err)).complete(
            "claude-haiku-5-5", MSGS, max_tokens=5, temperature=None, timeout=5)
    assert e.value.retryable is retryable


async def test_chaos_provider_is_deterministic_with_seed():
    async def run():
        p = ChaosProvider("flaky", EchoProvider("echo"), error_rate=0.5, seed=1)
        out = []
        for _ in range(20):
            try:
                await p.complete("m", MSGS, max_tokens=5, temperature=None, timeout=1)
                out.append(1)
            except ProviderError:
                out.append(0)
        return out

    a, b = await run(), await run()
    assert a == b and 0 < sum(a) < 20


def test_build_providers_handles_disabled_chaos_and_unknown():
    ps = build_providers({"echo": {"type": "echo"}, "off": {"type": "ollama", "enabled": False},
                          "flaky": {"type": "chaos", "inner": "echo", "error_rate": 0.1}})
    assert ps["off"].enabled is False and isinstance(ps["flaky"], ChaosProvider)
    with pytest.raises(ValueError):
        build_providers({"x": {"type": "mystery"}})


def test_env_expansion(monkeypatch):
    monkeypatch.setenv("GW_TEST", "abc")
    assert expand_env("a=${GW_TEST} b=${GW_MISSING:-dflt} c=${GW_MISSING}") == "a=abc b=dflt c="


def test_shipped_config_is_valid():
    from gateway.config import load_settings
    s = load_settings("config/gateway.yaml")
    assert {"smart", "fast", "local", "echo"} <= set(s.routes)
    assert s.price("databricks", "databricks-llama-4-maverick").output_per_mtok == 1.5


# --- streaming wire formats -------------------------------------------------------------------------------------

async def collect(gen):
    return [c async for c in gen]


async def test_openai_compatible_stream_parses_sse_and_usage():
    sse = "".join(f"data: {json.dumps(d)}\n\n" for d in [
        {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {"content": "Hel"}, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {"content": [{"type": "reasoning", "summary": []},
                                                        {"type": "text", "text": "lo"}]}, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]},
        {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}},
    ]) + "data: [DONE]\n\n"
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    p = OpenAICompatProvider("databricks", "https://x/serving-endpoints", lambda: {}, client=mock_client(handler))
    chunks = await collect(p.stream("m", MSGS, max_tokens=5, temperature=None, timeout=5))
    assert "".join(c.text for c in chunks) == "Hello"
    assert chunks[-1].done and (chunks[-1].input_tokens, chunks[-1].output_tokens) == (7, 2)
    assert chunks[-1].finish_reason == "length"
    assert seen["stream"] is True and seen["stream_options"] == {"include_usage": True}


async def test_ollama_stream_parses_ndjson():
    lines = [{"message": {"content": "a"}, "done": False}, {"message": {"content": "b"}, "done": False},
             {"message": {"content": ""}, "done": True, "prompt_eval_count": 4, "eval_count": 2, "done_reason": "stop"}]
    body = "\n".join(json.dumps(x) for x in lines) + "\n"
    p = OllamaProvider("ollama", client=mock_client(lambda req: httpx.Response(200, text=body)))
    chunks = await collect(p.stream("gemma", MSGS, max_tokens=5, temperature=None, timeout=5))
    assert [c.text for c in chunks if not c.done] == ["a", "b"]
    assert chunks[-1].done and (chunks[-1].input_tokens, chunks[-1].output_tokens) == (4, 2)


@pytest.mark.parametrize("status,retryable", [(401, False), (503, True)])
async def test_stream_http_errors_are_classified_before_any_chunk(status, retryable):
    p = OllamaProvider("ollama", client=mock_client(lambda req: httpx.Response(status, text="nope")))
    with pytest.raises(ProviderError) as e:
        await collect(p.stream("gemma", MSGS, max_tokens=5, temperature=None, timeout=5))
    assert e.value.retryable is retryable and e.value.status == status


class FakeStream:
    def __init__(self, pieces, final):
        self.pieces, self.final = pieces, final

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    async def text_stream(self):
        for p in self.pieces:
            yield p

    async def get_final_message(self):
        return self.final


async def test_anthropic_stream_maps_text_usage_and_stop_reason():
    final = SimpleNamespace(usage=SimpleNamespace(input_tokens=9, output_tokens=3), stop_reason="max_tokens")
    fake = FakeAnthropic(None)
    fake.messages.stream = lambda **kw: (fake.messages.__dict__.update(kwargs=kw), FakeStream(["Hi", "!"], final))[1]
    chunks = await collect(AnthropicMessagesProvider("anthropic", fake).stream(
        "claude-haiku-5-5", MSGS, max_tokens=50, temperature=0.2, timeout=5))
    assert [c.text for c in chunks[:-1]] == ["Hi", "!"]
    assert chunks[-1].done and chunks[-1].finish_reason == "length" and chunks[-1].output_tokens == 3
    assert fake.messages.kwargs["system"] == "be brief" and "temperature" not in fake.messages.kwargs

"""Server-sent events: OpenAI chunk format, failover before the first token, and honest failure after it."""
import json

from conftest import SUPPORT_KEY, Scripted, chat, fatal, retryable
from gateway.providers.base import ProviderError, StreamChunk


def events(text: str) -> list:
    out = []
    for block in text.strip().split("\n\n"):
        assert block.startswith("data: "), block
        data = block[6:]
        out.append(data if data == "[DONE]" else json.loads(data))
    return out


class Streamer(Scripted):
    """Streams `pieces`; optionally raises after `fail_after` pieces have been sent."""

    def __init__(self, name, pieces=("Hel", "lo", " there"), fail_after=None, **kw):
        super().__init__(name, **kw)
        self.pieces, self.fail_after = list(pieces), fail_after

    async def stream(self, model, messages, *, max_tokens, temperature, timeout):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        for i, p in enumerate(self.pieces):
            if self.fail_after is not None and i == self.fail_after:
                raise ProviderError(f"{self.name} connection reset", retryable=True)
            yield StreamChunk(text=p)
        yield StreamChunk(done=True, input_tokens=self.in_tok, output_tokens=self.out_tok, finish_reason="stop")


async def test_stream_is_openai_compatible(build):
    c = await build(primary=Streamer("primary"))
    r = await chat(c, stream=True, stream_options={"include_usage": True})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["x-gateway-served-by"] == "primary/p"
    ev = events(r.text)
    assert ev[-1] == "[DONE]"
    assert ev[0]["object"] == "chat.completion.chunk" and ev[0]["choices"][0]["delta"] == {"role": "assistant",
                                                                                           "content": ""}
    text = "".join(e["choices"][0]["delta"].get("content", "") for e in ev[:-1] if e["choices"])
    assert text == "Hello there"
    final = next(e for e in ev[:-1] if e["choices"] and e["choices"][0]["finish_reason"])
    assert final["choices"][0]["finish_reason"] == "stop" and final["x_gateway"]["served_by"] == "primary/p"
    assert ev[-2]["choices"] == [] and ev[-2]["usage"] == {"prompt_tokens": 10, "completion_tokens": 5,
                                                          "total_tokens": 15}
    assert len({e["id"] for e in ev[:-1]}) == 1  # one id across the whole stream


async def test_stream_fails_over_before_the_first_token(build):
    primary = Streamer("primary", errors=[retryable(), retryable()])
    c = await build(primary=primary, backup=Streamer("backup", pieces=("from backup",)))
    r = await chat(c, stream=True)
    assert r.headers["x-gateway-served-by"] == "backup/b" and r.headers["x-gateway-fell-back"] == "true"
    ev = events(r.text)
    assert "".join(e["choices"][0]["delta"].get("content", "") for e in ev[:-1] if e["choices"]) == "from backup"
    attempts = ev[-2]["x_gateway"]["attempts"]
    assert [a["outcome"] for a in attempts] == ["error", "error", "ok"] and primary.calls == 2


async def test_failure_after_first_token_ends_with_an_error_event_not_a_silent_switch(build):
    backup = Streamer("backup")
    c = await build(primary=Streamer("primary", fail_after=2), backup=backup)
    r = await chat(c, stream=True)
    ev = events(r.text)
    sent = "".join(e["choices"][0]["delta"].get("content", "") for e in ev if isinstance(e, dict) and e.get("choices"))
    assert sent == "Hello"  # what reached the client before the failure
    assert any(isinstance(e, dict) and e.get("error", {}).get("code") == "upstream_error" for e in ev)
    assert ev[-1] == "[DONE]" and backup.calls == 0
    assert not any(isinstance(e, dict) and e.get("choices") and e["choices"][0].get("finish_reason") for e in ev)


async def test_stream_502_when_every_target_fails_before_starting(build):
    c = await build(primary=Streamer("primary", errors=[fatal()]), backup=Streamer("backup", errors=[fatal()]))
    r = await chat(c, stream=True)
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_unavailable"


async def test_stream_charges_budget_and_tokens_like_a_normal_call(build):
    # primary/p costs 1000/2000 $ per Mtok: 1000 in + 500 out = $2, over research's $1 budget.
    c = await build(primary=Streamer("primary", in_tok=1000, out_tok=500))
    assert (await chat(c, stream=True)).status_code == 200
    usage = (await c.get("/v1/usage", headers={"Authorization": "Bearer sk-demo-research"})).json()
    assert usage["spent_usd"] == 2.0
    assert (await chat(c, stream=True)).status_code == 402


async def test_providers_without_native_streaming_still_stream(build):
    c = await build(primary=Scripted("primary", text="one shot"))  # complete() only
    ev = events((await chat(c, stream=True)).text)
    assert "".join(e["choices"][0]["delta"].get("content", "") for e in ev[:-1] if e["choices"]) == "one shot"


async def test_echo_streams_word_by_word_and_rate_limits_still_apply(build):
    c = await build()
    r = await chat(c, key=SUPPORT_KEY, model="echo", content="a b c", stream=True)
    pieces = [e["choices"][0]["delta"].get("content") for e in events(r.text)[1:-1] if e["choices"]]
    assert pieces[:3] == ["a", " b", " c"]
    await chat(c, key=SUPPORT_KEY, model="echo")
    assert (await chat(c, key=SUPPORT_KEY, model="echo", stream=True)).status_code == 429

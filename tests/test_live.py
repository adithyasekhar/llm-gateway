"""Bad days in production, against real processes: gateway replicas (uvicorn), a Redis server they share, and two fake
model providers that speak the OpenAI API over HTTP. Everything can be slowed down, broken or killed mid-request."""
import asyncio
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COOLDOWN_S = 1.5


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Upstream:
    """A model provider. mode: ok | down (503) | slow (answers after `delay`). Prompts over 1000 characters get the 400
    a real provider returns when a prompt doesn't fit the model."""

    def __init__(self, name):
        self.name, self.mode, self.delay, self.calls, self.hung_up = name, "ok", 0.0, 0, 0

    async def start(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def _serve(self, reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
            length = int(head.split("content-length:")[1].split("\r\n")[0])
            body = json.loads(await reader.readexactly(length))
            self.calls += 1
            if self.mode == "slow":
                await asyncio.sleep(self.delay)
            if self.mode == "down":
                await self._json(writer, 503, {"error": "overloaded"})
            elif len(body["messages"][-1]["content"]) > 1000:
                await self._json(writer, 400, {"error": "prompt is too long"})
            elif body.get("stream"):
                await self._stream(writer)
            else:
                await self._json(writer, 200, {
                    "choices": [{"message": {"content": f"hello from {self.name}"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 10}})
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def _json(self, writer, status, obj):
        data = json.dumps(obj).encode()
        writer.write(f"HTTP/1.1 {status} X\r\ncontent-type: application/json\r\ncontent-length: {len(data)}\r\n"
                     f"connection: close\r\n\r\n".encode() + data)
        await writer.drain()

    async def _stream(self, writer):
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\nconnection: close\r\n\r\n")
        try:
            for _ in range(200):  # ten seconds of talking, unless the listener leaves
                writer.write(b'data: {"choices": [{"delta": {"content": "word "}}]}\n\n')
                await writer.drain()
                await asyncio.sleep(0.05)
        except ConnectionError:
            self.hung_up += 1


class World:
    def __init__(self, tmp_path):
        self.tmp, self.procs, self.redis_port = tmp_path, [], free_port()
        self.primary, self.backup = Upstream("primary"), Upstream("backup")

    async def start(self, replicas=1, redis=True, **team):
        await self.primary.start()
        await self.backup.start()
        if redis:
            self.start_redis()
        sha = lambda k: hashlib.sha256(k.encode()).hexdigest()  # noqa: E731
        limits = {"requests_per_minute": 100000, "tokens_per_minute": 10_000_000}
        config = {
            "redis_url": f"redis://127.0.0.1:{self.redis_port}/0?protocol=2", "backoff_base_s": 0.01,
            "circuit": {"failure_threshold": 3, "cooldown_s": COOLDOWN_S},
            "providers": {u.name: {"type": "openai", "base_url": u.url, "api_key_env": "FAKE_KEY"}
                          for u in (self.primary, self.backup)},
            "routes": {"smart": {"retries": 1, "targets": [{"provider": "primary", "model": "m", "timeout_s": 10},
                                                           {"provider": "backup", "model": "m", "timeout_s": 10}]}},
            "teams": {"alpha": {"key_sha256": [sha("alpha")], **limits, **team},
                      "beta": {"key_sha256": [sha("beta")], **limits}},
            "pricing": {"primary/m": {"input_per_mtok": 1000, "output_per_mtok": 1000}}}  # 2 cents a call
        path = self.tmp / "gateway.yaml"
        path.write_text(yaml.safe_dump(config))
        env = {**os.environ, "GATEWAY_CONFIG": str(path), "FAKE_KEY": "x"}
        ports = [free_port() for _ in range(replicas)]
        for p in ports:
            self.procs.append(subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "--factory", "gateway.app:create_app", "--port", str(p),
                 "--log-level", "warning"], cwd=ROOT, env=env))
        self.http = [httpx.AsyncClient(base_url=f"http://127.0.0.1:{p}", timeout=20) for p in ports]
        for c in self.http:
            for _ in range(200):
                try:
                    await c.get("/healthz")
                    break
                except httpx.TransportError:
                    await asyncio.sleep(0.1)
            else:
                raise RuntimeError("the gateway did not start")

    def start_redis(self):
        self.redis = subprocess.Popen([sys.executable, str(ROOT / "tests" / "redis_server.py"), str(self.redis_port)])
        self.procs.append(self.redis)
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", self.redis_port)) == 0:
                    return
            time.sleep(0.1)
        raise RuntimeError("redis did not start")

    def ask(self, team="alpha", replica=0, content="hi", **extra):
        return self.http[replica].post("/v1/chat/completions", headers={"Authorization": f"Bearer {team}"}, json={
            "model": "smart", "max_tokens": 20, "messages": [{"role": "user", "content": content}], **extra})

    async def spent(self, team="alpha"):
        r = await self.http[0].get("/v1/usage", headers={"Authorization": f"Bearer {team}"})
        return r.json()["spent_usd"]

    async def stop(self):
        for c in getattr(self, "http", []):
            await c.aclose()
        for p in self.procs:
            p.kill()
            p.wait(10)
        for u in (self.primary, self.backup):
            u.server.close()


@pytest.fixture
async def world(tmp_path):
    w = World(tmp_path)
    yield w
    await w.stop()


def served_by(r):
    return r.json()["x_gateway"]["served_by"]


async def test_one_teams_bad_prompts_do_not_cost_everyone_the_primary_model(world):
    """Alpha keeps sending prompts that are too long. That's alpha's mistake, not an outage of the primary."""
    await world.start()
    for _ in range(5):
        r = await world.ask("alpha", content="x" * 2000)
        assert r.status_code == 400 and r.json()["error"]["code"] == "request_rejected"  # and not a retryable 5xx
    r = await world.ask("beta")
    assert r.status_code == 200 and served_by(r) == "primary/m"


async def test_provider_outage_and_recovery_without_one_failed_request(world):
    await world.start()
    seen = []

    async def traffic(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            rs = await asyncio.gather(*(world.ask() for _ in range(4)))
            assert [r.status_code for r in rs] == [200] * 4
            seen.extend(served_by(r) for r in rs)

    await traffic(0.5)
    assert set(seen) == {"primary/m"}
    world.primary.mode = "down"
    before = world.primary.calls
    await traffic(1.0)
    assert world.primary.calls - before <= 10  # the breaker stopped hammering it
    assert seen[-1] == "backup/m"
    world.primary.mode = "ok"
    await asyncio.sleep(COOLDOWN_S)
    await traffic(0.5)
    assert seen[-4:] == ["primary/m"] * 4


async def test_redis_goes_down_and_comes_back(world):
    """No limits can be checked, so calls are refused: quickly, clearly, and only until Redis is back."""
    await world.start()
    assert (await world.ask()).status_code == 200
    calls = world.primary.calls
    world.redis.kill()
    world.redis.wait(10)
    t = time.monotonic()
    r = await world.ask()
    assert r.status_code == 503 and r.json()["error"]["code"] == "state_store_unavailable"
    assert r.headers["retry-after"] and time.monotonic() - t < 5
    assert world.primary.calls == calls  # nothing was spent
    u = await world.http[0].get("/v1/usage", headers={"Authorization": "Bearer alpha"})
    assert u.status_code == 503 and (await world.http[0].get("/healthz")).status_code == 200
    world.start_redis()
    assert (await world.ask()).status_code == 200


async def test_redis_accepts_connections_but_never_answers(world):
    """A frozen host is worse than a dead one: nothing is refused, so only a timeout gets us out."""
    open_conns = []
    silent = await asyncio.start_server(lambda r, w: open_conns.append(w), "127.0.0.1", world.redis_port)
    await world.start(redis=False)
    t = time.monotonic()
    r = await world.ask()
    assert r.status_code == 503 and time.monotonic() - t < 12
    assert open_conns and world.primary.calls == 0
    silent.close()
    for w in open_conns:
        w.close()


@pytest.mark.parametrize("stream", [False, True])
async def test_redis_dies_while_the_model_is_answering(world, stream):
    """The answer has been paid for: the client must get it even though its cost can't be recorded right now."""
    await world.start()
    world.primary.mode, world.primary.delay = "slow", 1.0
    if stream:
        async def short(writer):
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\nconnection: close\r\n\r\n"
                         b'data: {"choices": [{"delta": {"content": "hello"}, "finish_reason": "stop"}]}\n\n'
                         b"data: [DONE]\n\n")
            await writer.drain()
        world.primary._stream = short
    call = asyncio.create_task(world.ask(stream=stream))
    while not world.primary.calls:
        await asyncio.sleep(0.02)
    world.redis.kill()
    r = await call
    assert r.status_code == 200 and "hello" in r.text
    assert not stream or r.text.rstrip().endswith("data: [DONE]")
    m = (await world.http[0].get("/metrics")).text
    assert 'gateway_unrecorded_cost_usd_total{team="alpha"}' in m


async def test_two_replicas_share_one_rate_limit(world):
    await world.start(replicas=2, requests_per_minute=20)
    rs = await asyncio.gather(*(world.ask("alpha", replica=i % 2) for i in range(60)))
    codes = [r.status_code for r in rs]
    assert {c for c in codes} == {200, 429}, [r.text for r in rs if r.status_code not in (200, 429)][:3]
    assert 20 <= codes.count(200) <= 22  # one more is allowed every 3 s
    others = await asyncio.gather(*(world.ask("beta", replica=i % 2) for i in range(20)))
    assert [r.status_code for r in others] == [200] * 20  # alpha's burst is alpha's problem


async def test_budget_runs_out_during_a_burst(world):
    """$0.20 buys ten calls. Overshoot is limited to the calls already in flight, on every replica together."""
    await world.start(replicas=2, monthly_budget_usd=0.20)
    codes = []
    for _ in range(8):
        codes += [r.status_code for r in await asyncio.gather(*(world.ask("alpha", replica=i % 2) for i in range(4)))]
    assert 10 <= codes.count(200) <= 13 and codes[-4:] == [402] * 4
    assert await world.spent() == pytest.approx(0.02 * codes.count(200))


async def test_user_closes_the_tab_mid_answer(world):
    """The provider must be told to stop (it bills per token), and what was already generated is charged."""
    await world.start()
    async with world.http[0].stream("POST", "/v1/chat/completions", headers={"Authorization": "Bearer alpha"}, json={
            "model": "smart", "stream": True, "messages": [{"role": "user", "content": "talk"}]}) as r:
        n = 0
        async for _ in r.aiter_lines():
            n += 1
            if n > 10:
                break
    for _ in range(40):
        if world.primary.hung_up:
            break
        await asyncio.sleep(0.05)
    assert world.primary.hung_up == 1
    await asyncio.sleep(0.2)
    assert 0 < await world.spent() < 0.1

"""End-to-end behaviour of /v1/chat/completions: routing, failover, circuit breaking, budgets, limits."""
from conftest import SUPPORT_KEY, Scripted, chat, fatal, make_settings, retryable

from gateway.circuit import CircuitBreaker
from gateway.providers.base import Provider


async def test_success_on_primary_returns_openai_shape(build):
    c = await build()
    r = await chat(c)
    assert r.status_code == 200
    d = r.json()
    assert d["object"] == "chat.completion" and d["model"] == "smart"
    assert d["choices"][0]["message"] == {"role": "assistant", "content": "ok"}
    assert d["usage"] == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    assert d["x_gateway"]["served_by"] == "primary/p" and d["x_gateway"]["fell_back"] is False
    assert abs(d["x_gateway"]["cost_usd"] - (10 * 1000 + 5 * 2000) / 1e6) < 1e-9
    assert r.headers["x-gateway-served-by"] == "primary/p"
    assert "x-ratelimit-remaining-requests" in r.headers


async def test_retryable_error_is_retried_then_falls_back(build):
    primary = Scripted("primary", errors=[retryable(), retryable()])
    c = await build(primary=primary)
    d = (await chat(c)).json()
    assert d["x_gateway"]["served_by"] == "backup/b"
    assert [a["outcome"] for a in d["x_gateway"]["attempts"]] == ["error", "error", "ok"]
    assert primary.calls == 2  # first try + one retry


async def test_retryable_error_then_success_stays_on_primary(build):
    c = await build(primary=Scripted("primary", errors=[retryable()]))
    d = (await chat(c)).json()
    assert d["x_gateway"]["served_by"] == "primary/p" and d["x_gateway"]["fell_back"] is True


async def test_non_retryable_error_fails_over_immediately(build):
    primary = Scripted("primary", errors=[fatal()])
    c = await build(primary=primary)
    d = (await chat(c)).json()
    assert d["x_gateway"]["served_by"] == "backup/b"
    assert primary.calls == 1


async def test_all_targets_failing_returns_502_with_attempts(build):
    c = await build(primary=Scripted("primary", errors=[fatal()]), backup=Scripted("backup", errors=[fatal()]))
    r = await chat(c)
    assert r.status_code == 502
    attempts = r.json()["error"]["attempts"]
    assert [(a["provider"], a["outcome"]) for a in attempts] == [("primary", "error"), ("backup", "error")]


async def test_circuit_opens_and_skips_failing_target(build):
    primary = Scripted("primary", errors=[retryable()] * 10)
    c = await build(primary=primary, breaker=CircuitBreaker(threshold=3, cooldown_s=60))
    await chat(c)  # 2 failures (try + retry)
    await chat(c)  # 3rd failure opens the circuit
    assert primary.calls == 3
    d = (await chat(c)).json()  # primary is now skipped without being called
    assert primary.calls == 3
    assert d["x_gateway"]["attempts"][0]["outcome"] == "skipped_open_circuit"
    assert d["x_gateway"]["served_by"] == "backup/b"
    health = (await c.get("/healthz")).json()
    assert health["circuits"]["primary/p"] == "open"


async def test_disabled_provider_is_skipped(build):
    off = Provider()
    off.name = "primary"
    off.disable("no credentials")
    c = await build(primary=off)
    d = (await chat(c)).json()
    assert d["x_gateway"]["attempts"][0] == {"provider": "primary", "model": "p", "outcome": "skipped_disabled",
                                            "latency_ms": 0.0, "error": "no credentials"}


async def test_auth_and_request_validation(build):
    c = await build()
    assert (await chat(c, key="sk-wrong")).status_code == 401
    assert (await c.post("/v1/chat/completions", json={"model": "smart", "messages": []})).status_code in (401, 422)
    assert (await chat(c, model="nope")).status_code == 404
    assert (await chat(c, key=SUPPORT_KEY, model="smart")).json()["error"]["code"] == "model_not_allowed"
    assert (await chat(c, stream=True)).status_code == 400


async def test_budget_blocks_team_once_spent(build):
    # Each call costs 1000*1000/1e6 + 500*2000/1e6 = $2, over the $1 budget.
    c = await build(primary=Scripted("primary", in_tok=1000, out_tok=500))
    assert (await chat(c)).status_code == 200
    r = await chat(c)
    assert r.status_code == 402 and r.json()["error"]["code"] == "budget_exceeded"
    usage = (await c.get("/v1/usage", headers={"Authorization": "Bearer sk-demo-research"})).json()
    assert usage["spent_usd"] == 2.0 and usage["monthly_budget_usd"] == 1.0


async def test_rate_limit_returns_429_with_retry_after(build):
    c = await build()
    codes = [(await chat(c, key=SUPPORT_KEY, model="echo")).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    r = await chat(c, key=SUPPORT_KEY, model="echo")
    assert int(r.headers["retry-after"]) >= 1


async def test_request_bigger_than_team_token_limit_is_rejected(build):
    c = await build()
    r = await chat(c, key=SUPPORT_KEY, model="echo", max_tokens=6000)
    assert r.status_code == 400 and r.json()["error"]["code"] == "request_too_large"


async def test_failed_request_refunds_rate_limit_tokens(build, redis):
    settings = make_settings()
    settings.teams["research"].tokens_per_minute = 1000
    c = await build(settings=settings, primary=Scripted("primary", errors=[fatal()] * 9),
                    backup=Scripted("backup", errors=[fatal()] * 9))
    for _ in range(5):  # each reserves ~515 tokens; without refunds the 2nd would be rejected
        assert (await chat(c, max_tokens=512)).status_code == 502


async def test_metrics_endpoint_exposes_counters(build):
    c = await build(primary=Scripted("primary", errors=[fatal()]))
    await chat(c)
    text = (await c.get("/metrics")).text
    assert 'gateway_requests_total{route="smart",status="ok",team="research"} 1.0' in text
    assert 'gateway_fallbacks_total{route="smart",served_by="backup"} 1.0' in text
    assert 'gateway_upstream_attempts_total{model="p",outcome="error",provider="primary"} 1.0' in text


async def test_models_lists_only_allowed_routes(build):
    c = await build()
    d = (await c.get("/v1/models", headers={"Authorization": f"Bearer {SUPPORT_KEY}"})).json()
    assert [m["id"] for m in d["data"]] == ["echo"]

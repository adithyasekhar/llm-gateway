"""Token-bucket Lua scripts and budget counters, run against an in-process Redis with Lua."""
from datetime import datetime, timezone

from gateway.circuit import CircuitBreaker
from gateway.limits import BudgetTracker, RateLimiter, estimate_tokens


async def test_request_bucket_allows_burst_then_blocks_and_refills(redis):
    rl = RateLimiter(redis)
    results = [(await rl.acquire("t", rpm=3, tpm=10_000, cost=1, now_ms=1_000)).allowed for _ in range(4)]
    assert results == [True, True, True, False]
    blocked = await rl.acquire("t", rpm=3, tpm=10_000, cost=1, now_ms=1_000)
    assert abs(blocked.retry_after_s - 20.0) < 0.01  # 3/min refills one request every 20 s
    assert (await rl.acquire("t", rpm=3, tpm=10_000, cost=1, now_ms=21_000)).allowed


async def test_rejection_by_token_bucket_does_not_consume_a_request(redis):
    rl = RateLimiter(redis)
    d = await rl.acquire("t", rpm=1, tpm=100, cost=500, now_ms=0)
    assert not d.allowed and d.requests_left == 1.0 and d.tokens_left == 100.0
    assert (await rl.acquire("t", rpm=1, tpm=100, cost=50, now_ms=0)).allowed


async def test_adjust_refunds_and_charges_tokens(redis):
    rl = RateLimiter(redis)
    await rl.acquire("t", rpm=10, tpm=1000, cost=800, now_ms=0)
    assert await rl.adjust("t", 1000, -700, now_ms=0) == 900.0   # estimate was 800, real use 100
    assert await rl.adjust("t", 1000, 5000, now_ms=0) == -1000.0  # floors at -capacity


async def test_server_clock_path_works(redis):
    rl = RateLimiter(redis)
    assert (await rl.acquire("t", rpm=5, tpm=100, cost=1)).allowed  # now_ms=-1 uses Redis TIME


async def test_budget_charges_per_month(redis):
    month = {"now": datetime(2026, 12, 31, tzinfo=timezone.utc)}
    b = BudgetTracker(redis, clock=lambda: month["now"])
    await b.charge("t", 0.25)
    await b.charge("t", 0.5)
    assert await b.spent("t") == 0.75
    month["now"] = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert await b.spent("t") == 0.0


def test_estimate_tokens():
    assert estimate_tokens([{"role": "user", "content": "x" * 400}], max_tokens=50) == 150


def test_circuit_half_open_allows_one_probe():
    now = {"t": 0.0}
    cb = CircuitBreaker(threshold=2, cooldown_s=10, clock=lambda: now["t"])
    cb.failure("k"); cb.failure("k")
    assert cb.state("k") == "open" and not cb.allow("k")
    now["t"] = 10.0
    assert cb.state("k") == "half_open"
    assert cb.allow("k") and not cb.allow("k")  # one probe at a time
    cb.failure("k")  # failed probe re-opens
    assert cb.state("k") == "open"
    now["t"] = 20.0
    assert cb.allow("k")
    cb.success("k")
    assert cb.state("k") == "closed"


def test_circuit_release_frees_an_abandoned_probe():
    now = {"t": 0.0}
    cb = CircuitBreaker(threshold=1, cooldown_s=5, clock=lambda: now["t"])
    cb.failure("k")
    now["t"] = 5.0
    assert cb.allow("k")
    cb.release("k")
    assert cb.allow("k")

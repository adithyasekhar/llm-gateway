"""Per-team rate limits (Redis token buckets) and monthly budgets (Redis counters).

Both live in Redis so that every gateway replica enforces the same limits.

Rate limits are two token buckets per team, checked and charged in one atomic Lua script:
  requests bucket: capacity = requests_per_minute, refills at rpm/60 per second, each call costs 1
  tokens bucket:   capacity = tokens_per_minute,   refills at tpm/60 per second, each call costs its estimate
A call is admitted only if BOTH buckets can pay, so a rejection never consumes anything. After the upstream
answers, the token bucket is corrected from the estimate to the real usage.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

_REFILL = """
local function refill(key, cap, rate, now)
  local b = redis.call('HMGET', key, 'tokens', 'ts')
  local tokens = tonumber(b[1])
  local ts = tonumber(b[2])
  if tokens == nil then tokens = cap; ts = now end
  return math.min(cap, tokens + math.max(0, now - ts) / 1000.0 * rate)
end
local now = tonumber(ARGV[1])
if now < 0 then
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
"""

ACQUIRE = _REFILL + """
local rcap, rrate = tonumber(ARGV[2]), tonumber(ARGV[3])
local tcap, trate, cost = tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6])
local r = refill(KEYS[1], rcap, rrate, now)
local t = refill(KEYS[2], tcap, trate, now)
local ok, wait = 1, 0
if r < 1 then ok = 0; wait = math.max(wait, (1 - r) / rrate * 1000) end
if t < cost then ok = 0; wait = math.max(wait, (cost - t) / trate * 1000) end
if ok == 1 then r = r - 1; t = t - cost end
redis.call('HSET', KEYS[1], 'tokens', tostring(r), 'ts', tostring(now))
redis.call('HSET', KEYS[2], 'tokens', tostring(t), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], 120000)
redis.call('PEXPIRE', KEYS[2], 120000)
return {ok, tostring(r), tostring(t), math.ceil(wait)}
"""

ADJUST = _REFILL + """
local cap, rate, delta = tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])
local t = math.max(-cap, refill(KEYS[1], cap, rate, now) - delta)
redis.call('HSET', KEYS[1], 'tokens', tostring(t), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], 120000)
return tostring(t)
"""


@dataclass
class Decision:
    allowed: bool
    requests_left: float
    tokens_left: float
    retry_after_s: float


class RateLimiter:
    def __init__(self, redis):
        self._acquire = redis.register_script(ACQUIRE)
        self._adjust = redis.register_script(ADJUST)

    async def acquire(self, team: str, rpm: int, tpm: int, cost: int, now_ms: int = -1) -> Decision:
        ok, r, t, wait = await self._acquire(keys=[f"rl:{team}:req", f"rl:{team}:tok"],
                                             args=[now_ms, rpm, rpm / 60, tpm, tpm / 60, cost])
        return Decision(bool(int(ok)), float(r), float(t), int(wait) / 1000)

    async def adjust(self, team: str, tpm: int, delta: int, now_ms: int = -1) -> float:
        """Charge `delta` more tokens (negative refunds) once real usage is known."""
        return float(await self._adjust(keys=[f"rl:{team}:tok"], args=[now_ms, tpm, tpm / 60, delta]))


class BudgetTracker:
    """Monthly spend per team in USD. Checked before a call and charged after it, so concurrent calls can
    overshoot a budget by at most the cost of the calls already in flight: a soft limit, by design."""

    def __init__(self, redis, clock=lambda: datetime.now(timezone.utc)):
        self._r = redis
        self._clock = clock

    def month(self) -> str:
        return self._clock().strftime("%Y-%m")

    def _key(self, team: str) -> str:
        return f"budget:{team}:{self.month()}"

    async def spent(self, team: str) -> float:
        v = await self._r.get(self._key(team))
        return float(v) if v is not None else 0.0

    async def charge(self, team: str, usd: float) -> float:
        key = self._key(team)
        total = float(await self._r.incrbyfloat(key, usd))
        await self._r.expire(key, 40 * 24 * 3600)
        return total


def estimate_tokens(messages: list[dict], max_tokens: int) -> int:
    """Cheap pre-call estimate (~4 characters per token) plus the most the reply can use."""
    return sum(len(m["content"]) for m in messages) // 4 + max_tokens

"""Rate limits and budgets in Amazon DynamoDB: the same behaviour as the Redis store, with no server to run.

One on-demand table holds every team's state, so it costs nothing while idle and works from Lambda, where a Redis
server would need a VPC and an always-on node.

Rate limits: each team's two token buckets (requests, tokens) live in ONE item, so a single conditional write
checks and charges both atomically, like the Redis Lua script. The write is conditioned on the item's version
number (optimistic concurrency): if another replica wrote first, re-read and try again. A rejected request writes
nothing, so it consumes nothing.

Budgets: one item per team per month, incremented with UpdateItem ADD, which DynamoDB applies atomically.

Items carry an `expires_at` attribute for DynamoDB TTL, so idle buckets and old months clean themselves up.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from decimal import Decimal

from .limits import Decision

MAX_CONFLICT_RETRIES = 20


def _now_ms() -> int:
    return int(time.time() * 1000)


def _refill(tokens: float, ts: int, cap: float, rate_per_s: float, now: int) -> float:
    return min(cap, tokens + max(0, now - ts) / 1000.0 * rate_per_s)


class ConflictError(RuntimeError):
    """Too many concurrent writers on one team's bucket; the caller should treat the request as rate limited."""


class DynamoRateLimiter:
    def __init__(self, table, clock=_now_ms):
        self._t = table
        self._clock = clock

    def _read(self, team: str) -> dict | None:
        return self._t.get_item(Key={"pk": f"rl#{team}"}, ConsistentRead=True).get("Item")

    def _write(self, team: str, item: dict | None, req: float, req_ts: int, tok: float, tok_ts: int) -> bool:
        from botocore.exceptions import ClientError

        version = int(item["ver"]) if item else 0
        try:
            self._t.put_item(
                Item={"pk": f"rl#{team}", "req": Decimal(repr(req)), "req_ts": req_ts,
                      "tok": Decimal(repr(tok)), "tok_ts": tok_ts, "ver": version + 1,
                      "expires_at": max(req_ts, tok_ts) // 1000 + 600},
                ConditionExpression="attribute_not_exists(pk)" if item is None else "ver = :v",
                **({} if item is None else {"ExpressionAttributeValues": {":v": version}}))
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    def _acquire(self, team: str, rpm: int, tpm: int, cost: int, now_ms: int) -> Decision:
        for _ in range(MAX_CONFLICT_RETRIES):
            now = self._clock() if now_ms < 0 else now_ms
            item = self._read(team)
            req = _refill(float(item["req"]), int(item["req_ts"]), rpm, rpm / 60, now) if item else float(rpm)
            tok = _refill(float(item["tok"]), int(item["tok_ts"]), tpm, tpm / 60, now) if item else float(tpm)
            wait = 0.0
            if req < 1:
                wait = max(wait, (1 - req) / (rpm / 60))
            if tok < cost:
                wait = max(wait, (cost - tok) / (tpm / 60))
            if wait > 0:
                return Decision(False, req, tok, wait)  # nothing written: a rejection consumes nothing
            if self._write(team, item, req - 1, now, tok - cost, now):
                return Decision(True, req - 1, tok - cost, 0.0)
        raise ConflictError(f"rate-limit state for {team!r} kept changing under concurrent writes")

    def _adjust(self, team: str, tpm: int, delta: int, now_ms: int) -> float:
        for _ in range(MAX_CONFLICT_RETRIES):
            now = self._clock() if now_ms < 0 else now_ms
            item = self._read(team)
            if item is None:
                return float(tpm)  # bucket expired: it is full again, nothing to correct
            tok = max(-tpm, _refill(float(item["tok"]), int(item["tok_ts"]), tpm, tpm / 60, now) - delta)
            # The request bucket is left exactly as it was, timestamp included.
            if self._write(team, item, float(item["req"]), int(item["req_ts"]), tok, now):
                return tok
        raise ConflictError(f"rate-limit state for {team!r} kept changing under concurrent writes")

    async def acquire(self, team: str, rpm: int, tpm: int, cost: int, now_ms: int = -1) -> Decision:
        return await asyncio.to_thread(self._acquire, team, rpm, tpm, cost, now_ms)

    async def adjust(self, team: str, tpm: int, delta: int, now_ms: int = -1) -> float:
        """Charge `delta` more tokens (negative refunds) once real usage is known."""
        return await asyncio.to_thread(self._adjust, team, tpm, delta, now_ms)


class DynamoBudgetTracker:
    """Monthly spend per team in USD; a soft limit, as with Redis (in-flight calls can overshoot)."""

    def __init__(self, table, clock=lambda: datetime.now(timezone.utc)):
        self._t = table
        self._clock = clock

    def month(self) -> str:
        return self._clock().strftime("%Y-%m")

    def _key(self, team: str) -> dict:
        return {"pk": f"budget#{team}#{self.month()}"}

    async def spent(self, team: str) -> float:
        item = (await asyncio.to_thread(self._t.get_item, Key=self._key(team), ConsistentRead=True)).get("Item")
        return float(item["spent"]) if item else 0.0

    async def charge(self, team: str, usd: float) -> float:
        expires = int(self._clock().timestamp()) + 40 * 24 * 3600
        r = await asyncio.to_thread(
            self._t.update_item, Key=self._key(team),
            UpdateExpression="ADD spent :usd SET expires_at = :exp",
            ExpressionAttributeValues={":usd": Decimal(repr(round(usd, 10))), ":exp": expires},
            ReturnValues="UPDATED_NEW")
        return float(r["Attributes"]["spent"])


def dynamo_table(url: str):
    """dynamodb://TABLE[?region=us-east-2] -> a boto3 Table resource."""
    from urllib.parse import parse_qs, urlparse

    import boto3

    u = urlparse(url)
    region = parse_qs(u.query).get("region", [None])[0]
    return boto3.resource("dynamodb", region_name=region).Table(u.netloc)

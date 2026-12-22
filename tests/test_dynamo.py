"""The DynamoDB store must behave exactly like the Redis one, including under concurrent writers."""
import threading
from datetime import datetime, timezone

import boto3
import httpx
import pytest
from moto import mock_aws

from conftest import RESEARCH_KEY, SUPPORT_KEY, chat, make_settings
from gateway.dynamo import DynamoBudgetTracker, DynamoRateLimiter

TABLE = "gw-state"


@pytest.fixture
def table(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_DEFAULT_REGION": "us-east-2"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-2")
        t = ddb.create_table(TableName=TABLE, KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
                             AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
                             BillingMode="PAY_PER_REQUEST")
        yield t


async def test_request_bucket_allows_burst_then_blocks_and_refills(table):
    rl = DynamoRateLimiter(table)
    results = [(await rl.acquire("t", rpm=3, tpm=10_000, cost=1, now_ms=1_000)).allowed for _ in range(4)]
    assert results == [True, True, True, False]
    blocked = await rl.acquire("t", rpm=3, tpm=10_000, cost=1, now_ms=1_000)
    assert abs(blocked.retry_after_s - 20.0) < 0.01
    assert (await rl.acquire("t", rpm=3, tpm=10_000, cost=1, now_ms=21_000)).allowed


async def test_rejection_writes_nothing(table):
    rl = DynamoRateLimiter(table)
    d = await rl.acquire("t", rpm=1, tpm=100, cost=500, now_ms=0)
    assert not d.allowed and d.requests_left == 1.0 and d.tokens_left == 100.0
    assert "Item" not in table.get_item(Key={"pk": "rl#t"})  # not even an item was created
    assert (await rl.acquire("t", rpm=1, tpm=100, cost=50, now_ms=0)).allowed


async def test_adjust_refunds_tokens_and_leaves_the_request_bucket_alone(table):
    rl = DynamoRateLimiter(table)
    await rl.acquire("t", rpm=10, tpm=1000, cost=800, now_ms=0)
    assert await rl.adjust("t", 1000, -700, now_ms=0) == 900.0
    assert await rl.adjust("t", 1000, 5000, now_ms=0) == -1000.0  # floors at -capacity
    item = table.get_item(Key={"pk": "rl#t"})["Item"]
    assert float(item["req"]) == 9.0 and int(item["req_ts"]) == 0


async def test_server_clock_path_works(table):
    assert (await DynamoRateLimiter(table).acquire("t", rpm=5, tpm=100, cost=1)).allowed


class AtomicCalls:
    """moto's in-memory backend is not thread-safe, but real DynamoDB applies each conditional write atomically.
    Serialising individual API calls restores that guarantee while threads still interleave between the read
    and the conditional write, which is the race optimistic concurrency has to handle.

    With `barrier`, each thread's first read waits until every thread has read, so they all start from the same
    version and the race happens on any machine, however the scheduler runs the threads."""

    def __init__(self, table, barrier: threading.Barrier | None = None):
        self._t, self._lock, self.conflicts = table, threading.Lock(), 0
        self._barrier, self._seen = barrier, threading.local()

    def get_item(self, **kw):
        with self._lock:
            item = self._t.get_item(**kw)
        if self._barrier is not None and not getattr(self._seen, "done", False):
            self._seen.done = True
            self._barrier.wait(timeout=30)
        return item

    def put_item(self, **kw):
        from botocore.exceptions import ClientError

        with self._lock:
            try:
                return self._t.put_item(**kw)
            except ClientError:
                self.conflicts += 1
                raise


def test_concurrent_replicas_never_overspend(table):
    """Eight 'replicas' race for a 20-request bucket. Optimistic concurrency must admit exactly 20."""
    atomic = AtomicCalls(table, barrier=threading.Barrier(8))
    rl = DynamoRateLimiter(atomic, clock=lambda: 0)  # frozen clock: no refill during the race
    admitted, lock = [], threading.Lock()

    def worker():
        for _ in range(10):
            d = rl._acquire("t", 20, 1_000_000, 1, -1)
            with lock:
                admitted.append(d.allowed)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sum(admitted) == 20 and len(admitted) == 80
    assert int(table.get_item(Key={"pk": "rl#t"})["Item"]["ver"]) == 20  # one successful write per admission
    assert atomic.conflicts >= 7  # all eight read version 0 first, so at least seven first writes lost the race


async def test_budget_charges_per_month(table):
    month = {"now": datetime(2026, 12, 31, tzinfo=timezone.utc)}
    b = DynamoBudgetTracker(table, clock=lambda: month["now"])
    await b.charge("t", 0.25)
    assert await b.charge("t", 0.5) == 0.75
    assert await b.spent("t") == 0.75
    month["now"] = datetime(2027, 1, 1, tzinfo=timezone.utc)
    assert await b.spent("t") == 0.0


async def test_gateway_runs_on_dynamodb_end_to_end(table):
    from gateway.app import create_app

    settings = make_settings(store_url=f"dynamodb://{TABLE}?region=us-east-2")
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c:
            r = await chat(c, model="echo")  # research team, echo route
            assert r.status_code == 200
            # support team: 2 requests per minute
            codes = [(await chat(c, key=SUPPORT_KEY, model="echo")).status_code for _ in range(3)]
            assert codes == [200, 200, 429]
            usage = (await c.get("/v1/usage", headers={"Authorization": f"Bearer {RESEARCH_KEY}"})).json()
            assert usage["spent_usd"] == 0.0  # echo is free
    assert "Item" in table.get_item(Key={"pk": "rl#support"})

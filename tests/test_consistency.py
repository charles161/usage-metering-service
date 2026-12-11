"""Writers, compactors and readers running at once must never show a wrong total.

The rollup is only correct if a reader can never observe a delta in both tables, or in neither,
while the compactor is moving it. These tests drive that race on purpose.
"""

import asyncio
import random
from datetime import datetime, timedelta
from typing import Any

import asyncpg
import httpx

from app.compactor import COMPACTOR_LOCK_KEY, compact
from tests.factories import auth, event, hours_ago

END = hours_ago(-1).replace(minute=0, second=0, microsecond=0)
START = END - timedelta(days=12)
SUB_HOUR_START = START + timedelta(minutes=17, microseconds=1)
METRICS = ["call_ms", "stt_ms", "llm_tokens", "tts_chars"]


def _batch(rng: random.Random, size: int) -> list[dict[str, Any]]:
    def occurred_at() -> datetime:
        recent = hours_ago(rng.uniform(0, 3))
        ten_days_late = hours_ago(24 * 10 + rng.uniform(0, 3))
        return recent if rng.random() < 0.8 else ten_days_late

    return [
        event(
            metric=rng.choice(METRICS),
            quantity=rng.randint(1, 5000),
            occurred_at=occurred_at().isoformat(),
        )
        for _ in range(size)
    ]


async def _total(client: httpx.AsyncClient, api_key: str, start: datetime) -> int:
    response = await client.get(
        "/v1/usage/summary",
        params={"from": start.isoformat(), "to": END.isoformat()},
        headers=auth(api_key),
    )
    assert response.status_code == 200, response.text
    return sum(row["total_quantity"] for row in response.json()["metrics"])


async def _timeseries_total(client: httpx.AsyncClient, api_key: str) -> int:
    response = await client.get(
        "/v1/usage/timeseries",
        params={"from": START.isoformat(), "to": END.isoformat(), "granularity": "day"},
        headers=auth(api_key),
    )
    assert response.status_code == 200, response.text
    return sum(row["total_quantity"] for row in response.json()["buckets"])


async def test_totals_stay_exact_while_writers_compactors_and_readers_race(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    rng = random.Random(50_000_000)
    key = api_keys[1]
    acknowledged = 0
    sent = 0
    quiesced = asyncio.Event()
    drained = asyncio.Event()

    async def writer(batches: int) -> None:
        nonlocal acknowledged, sent
        for _ in range(batches):
            batch = _batch(rng, 25)
            quantity = sum(item["quantity"] for item in batch)
            sent += quantity
            for _attempt in range(2):  # every batch is retried in full
                response = await client.post(
                    "/v1/events/batch", json={"events": batch}, headers=auth(key)
                )
                assert response.status_code == 200, response.text
            acknowledged += quantity

    async def compactor() -> None:
        while not drained.is_set():
            await compact(admin, batch_size=3)
            await asyncio.sleep(0)

    async def reader() -> int:
        exact_reads = 0
        while not drained.is_set():
            writers_were_done = quiesced.is_set()
            floor = acknowledged
            total = await _total(client, key, START)
            if writers_were_done:
                assert total == sent, "total moved while only the compactor was running"
                assert await _timeseries_total(client, key) == sent
                exact_reads += 1
            else:
                assert floor <= total <= sent, "total outside what the writers had sent"
        return exact_reads

    async def scenario() -> int:
        await asyncio.gather(*(writer(batches=10) for _ in range(8)))
        async with admin.acquire() as holder:
            # Hold the compactor lock so a backlog builds, then release it under read load.
            await holder.execute("SELECT pg_advisory_lock($1)", COMPACTOR_LOCK_KEY)
            await asyncio.gather(*(writer(batches=4) for _ in range(8)))
            backlog: int = await admin.fetchval("SELECT count(*) FROM usage_hourly_deltas")
            quiesced.set()
            await holder.execute("SELECT pg_advisory_unlock($1)", COMPACTOR_LOCK_KEY)
        async with asyncio.timeout(60):
            while await admin.fetchval("SELECT count(*) FROM usage_hourly_deltas") > 0:
                await asyncio.sleep(0.01)
        drained.set()
        return backlog

    async with asyncio.TaskGroup() as tasks:
        scenario_task = tasks.create_task(scenario())
        tasks.create_task(compactor())
        tasks.create_task(compactor())
        readers = [tasks.create_task(reader()) for _ in range(6)]

    assert scenario_task.result() > 100, "no backlog built up; the drain was not exercised"
    assert sum(task.result() for task in readers) > 20, "readers barely ran during the drain"
    events_total = await admin.fetchval("SELECT SUM(quantity)::bigint FROM usage_events")
    rollup_total = await admin.fetchval("SELECT SUM(quantity_sum)::bigint FROM usage_hourly")
    assert events_total == rollup_total == sent == await _total(client, key, START)
    assert await _total(client, key, SUB_HOUR_START) == await admin.fetchval(
        "SELECT SUM(quantity)::bigint FROM usage_events"
        " WHERE occurred_at >= $1 AND occurred_at < $2",
        SUB_HOUR_START,
        END,
    )
    from_events = (
        "SELECT tenant_id, metric_id, date_trunc('hour', occurred_at, 'UTC'),"
        " SUM(quantity)::bigint, COUNT(*) FROM usage_events GROUP BY 1, 2, 3"
    )
    from_rollup = (
        "SELECT tenant_id, metric_id, bucket_hour, quantity_sum, event_count FROM usage_hourly"
    )
    drift = await admin.fetch(
        f"({from_events} EXCEPT {from_rollup}) UNION ALL ({from_rollup} EXCEPT {from_events})"
    )
    assert drift == [], "usage_hourly disagrees with usage_events"

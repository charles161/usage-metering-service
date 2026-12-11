import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import asyncpg
import httpx
from asgi_lifespan import LifespanManager

from app.compactor import COMPACTOR_LOCK_KEY, compact
from app.config import Settings
from app.main import create_app
from tests.factories import auth, event, hours_ago

HOUR = hours_ago(4).replace(minute=0, second=0, microsecond=0)


async def _add_delta(
    admin: asyncpg.Pool, quantity: int, tenant_id: int = 1, hour: datetime = HOUR
) -> None:
    await admin.execute(
        "INSERT INTO usage_hourly_deltas"
        " (tenant_id, metric_id, bucket_hour, quantity_sum, event_count)"
        " VALUES ($1, 3, $2, $3, 1)",
        tenant_id,
        hour,
        quantity,
    )


async def _rollup(admin: asyncpg.Pool) -> list[tuple[int, datetime, int, int]]:
    rows = await admin.fetch(
        "SELECT tenant_id, bucket_hour, quantity_sum, event_count FROM usage_hourly"
        " ORDER BY tenant_id, bucket_hour"
    )
    return [tuple(row) for row in rows]


async def _pending(admin: asyncpg.Pool) -> int:
    pending: int = await admin.fetchval("SELECT count(*) FROM usage_hourly_deltas")
    return pending


async def _wait_until_compacted(admin: asyncpg.Pool) -> None:
    async with asyncio.timeout(5):
        while await _pending(admin) > 0:
            await asyncio.sleep(0.02)


@asynccontextmanager
async def _app_with_background_compactor(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(
        settings.model_copy(update={"compactor_enabled": True, "compactor_interval_seconds": 0.02})
    )
    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        yield http


async def test_compaction_folds_deltas_into_the_hourly_rollup(admin: asyncpg.Pool) -> None:
    await _add_delta(admin, 10)
    await _add_delta(admin, 5)
    await _add_delta(admin, 7, hour=HOUR + timedelta(hours=1))
    await _add_delta(admin, 100, tenant_id=2)

    compacted = await compact(admin, batch_size=1000)

    assert compacted == 4
    assert await _pending(admin) == 0
    assert await _rollup(admin) == [
        (1, HOUR, 15, 2),
        (1, HOUR + timedelta(hours=1), 7, 1),
        (2, HOUR, 100, 1),
    ]


async def test_later_compactions_add_to_existing_rollup_rows(admin: asyncpg.Pool) -> None:
    await _add_delta(admin, 10)
    await compact(admin, batch_size=1000)
    await _add_delta(admin, 32)

    await compact(admin, batch_size=1000)

    assert await _rollup(admin) == [(1, HOUR, 42, 2)]


async def test_compaction_drains_everything_in_batches(admin: asyncpg.Pool) -> None:
    for quantity in range(1, 11):
        await _add_delta(admin, quantity)

    compacted = await compact(admin, batch_size=3)

    assert compacted == 10
    assert await _rollup(admin) == [(1, HOUR, 55, 10)]


async def test_compaction_is_skipped_while_another_worker_holds_the_lock(
    admin: asyncpg.Pool,
) -> None:
    await _add_delta(admin, 10)

    async with admin.acquire() as other_worker:
        await other_worker.execute("SELECT pg_advisory_lock($1)", COMPACTOR_LOCK_KEY)
        try:
            compacted = await compact(admin, batch_size=1000)
        finally:
            await other_worker.execute("SELECT pg_advisory_unlock($1)", COMPACTOR_LOCK_KEY)

    assert compacted == 0
    assert await _pending(admin) == 1
    assert await _rollup(admin) == []


async def test_late_event_is_compacted_into_its_historical_hour(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    occurred_at = hours_ago(24 * 10)
    historical_hour = occurred_at.replace(minute=0, second=0, microsecond=0)
    await admin.execute("INSERT INTO usage_hourly VALUES (1, 3, $1, 1000, 10)", historical_hour)

    await client.post(
        "/v1/events",
        json=event(quantity=9, occurred_at=occurred_at.isoformat()),
        headers=auth(api_keys[1]),
    )
    await compact(admin, batch_size=1000)

    assert await _rollup(admin) == [(1, historical_hour, 1009, 11)]


async def test_health_reports_compaction_lag(
    client: httpx.AsyncClient, admin: asyncpg.Pool
) -> None:
    await admin.execute(
        "INSERT INTO usage_hourly_deltas"
        " (tenant_id, metric_id, bucket_hour, quantity_sum, event_count, created_at)"
        " VALUES (1, 3, $1, 10, 1, now() - interval '30 seconds')",
        HOUR,
    )
    await _add_delta(admin, 5)

    lagging = (await client.get("/health")).json()["compaction"]
    await compact(admin, batch_size=1000)
    caught_up = (await client.get("/health")).json()["compaction"]

    assert lagging["pending_deltas"] == 2
    assert 30 <= lagging["oldest_pending_seconds"] < 35
    assert caught_up == {"pending_deltas": 0, "oldest_pending_seconds": 0}


async def test_background_compactor_folds_ingested_events_without_being_asked(
    settings: Settings, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    async with _app_with_background_compactor(settings) as http:
        await http.post("/v1/events", json=event(quantity=64), headers=auth(api_keys[1]))
        await _wait_until_compacted(admin)

    assert [row[2:] for row in await _rollup(admin)] == [(64, 1)]


async def test_background_compactor_keeps_running_after_a_failed_pass(
    settings: Settings, admin: asyncpg.Pool
) -> None:
    async with _app_with_background_compactor(settings):
        await _add_delta(admin, 2**62)
        await _add_delta(admin, 2**62)
        await asyncio.sleep(0.2)
        assert await _pending(admin) == 2, "sum overflows BIGINT, so the pass must roll back"

        await admin.execute("DELETE FROM usage_hourly_deltas")
        await _add_delta(admin, 8)
        await _wait_until_compacted(admin)

    assert await _rollup(admin) == [(1, HOUR, 8, 1)]


async def test_background_compactor_recreates_a_missing_upcoming_partition(
    settings: Settings, admin: asyncpg.Pool
) -> None:
    upcoming = await admin.fetchval(
        "SELECT 'usage_events_' || to_char((now() + interval '13 days') AT TIME ZONE 'UTC',"
        " 'IYYY\"w\"IW')"
    )
    await admin.execute(f"DROP TABLE {upcoming}")

    async with _app_with_background_compactor(settings), asyncio.timeout(5):
        while await admin.fetchval("SELECT to_regclass($1)", upcoming) is None:
            await asyncio.sleep(0.02)

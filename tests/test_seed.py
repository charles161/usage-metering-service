from datetime import UTC, datetime, timedelta

import asyncpg
import httpx
import pytest

from app.config import Settings
from scripts.seed import SeedError, seed
from tests.factories import auth, event

ROWS = 30_000
TENANTS = 100


async def test_seed_loads_the_exact_row_count_with_a_matching_rollup(
    settings: Settings, admin: asyncpg.Pool
) -> None:
    await seed(settings.admin_database_url, rows=ROWS, tenants=TENANTS, days=90, jobs=4)

    facts = await admin.fetchrow(
        "SELECT count(*) AS rows, count(DISTINCT id) AS ids, count(DISTINCT event_id) AS event_ids,"
        " min(id) AS first_id, max(id) AS last_id,"
        " min(occurred_at) AS earliest, max(occurred_at) AS latest,"
        " count(DISTINCT tenant_id) AS tenants, count(DISTINCT metric_id) AS metrics"
        " FROM usage_events"
    )
    assert facts is not None
    now = datetime.now(UTC)
    assert (facts["rows"], facts["ids"], facts["event_ids"]) == (ROWS, ROWS, ROWS)
    assert (facts["first_id"], facts["last_id"]) == (1, ROWS)
    assert now - timedelta(days=90, hours=1) <= facts["earliest"] < facts["latest"] <= now
    assert facts["earliest"] < now - timedelta(days=89)
    assert (facts["tenants"], facts["metrics"]) == (TENANTS, 4)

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
    assert drift == []
    assert await admin.fetchval("SELECT count(*) FROM usage_hourly_deltas") == 0


async def test_seed_skews_volume_towards_the_largest_tenants(
    settings: Settings, admin: asyncpg.Pool
) -> None:
    await seed(settings.admin_database_url, rows=ROWS, tenants=TENANTS, days=90, jobs=4)

    shares = await admin.fetchrow(
        "SELECT count(*) FILTER (WHERE tenant_id = 1)::float8 / count(*) AS enterprise,"
        " count(*) FILTER (WHERE tenant_id BETWEEN 2 AND 10)::float8 / count(*) AS growth,"
        " count(*) FILTER (WHERE tenant_id > 10)::float8 / count(*) AS starter"
        " FROM usage_events"
    )
    assert shares is not None
    assert shares["enterprise"] == pytest.approx(0.40, abs=0.02)
    assert shares["growth"] == pytest.approx(0.35, abs=0.02)
    assert shares["starter"] == pytest.approx(0.25, abs=0.02)


async def test_seeded_partitions_are_attached_with_both_indexes_valid(
    settings: Settings, admin: asyncpg.Pool
) -> None:
    await seed(settings.admin_database_url, rows=ROWS, tenants=TENANTS, days=90, jobs=4)

    partitions = await admin.fetch(
        "SELECT p.relid::regclass::text AS name,"
        " (SELECT count(*) FROM pg_index i JOIN pg_inherits h ON h.inhrelid = i.indexrelid"
        "   WHERE i.indrelid = p.relid AND i.indisvalid) AS attached_indexes,"
        " (SELECT count(*) FROM pg_index i WHERE i.indrelid = p.relid) AS indexes,"
        " (SELECT count(*) FROM pg_constraint c WHERE c.conrelid = p.relid AND c.contype = 'c')"
        "   AS check_constraints"
        " FROM pg_partition_tree('usage_events') p WHERE p.isleaf"
    )
    assert len(partitions) >= 15
    assert {(row["indexes"], row["attached_indexes"]) for row in partitions} == {(2, 2)}
    assert {row["check_constraints"] for row in partitions} == {1}


async def test_api_serves_seeded_history_and_keeps_ingesting_after_it(
    settings: Settings, admin: asyncpg.Pool, client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    await seed(settings.admin_database_url, rows=ROWS, tenants=TENANTS, days=90, jobs=4)
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    window = {"from": (end - timedelta(days=91)).isoformat(), "to": end.isoformat()}

    summary = await client.get("/v1/usage/summary", params=window, headers=auth(api_keys[1]))
    page = await client.get("/v1/usage/events", params=window, headers=auth(api_keys[1]))
    ingested = await client.post("/v1/events", json=event(), headers=auth(api_keys[1]))

    raw = await admin.fetchrow(
        "SELECT SUM(quantity)::bigint AS quantity, count(*) AS events"
        " FROM usage_events WHERE tenant_id = 1 AND id <= $1",
        ROWS,
    )
    assert raw is not None
    metrics = summary.json()["metrics"]
    assert sum(row["total_quantity"] for row in metrics) == raw["quantity"]
    assert sum(row["event_count"] for row in metrics) == raw["events"]
    assert len(page.json()["events"]) == 50
    assert ingested.json()["accepted"] == 1
    assert await admin.fetchval("SELECT max(id) FROM usage_events") == ROWS + 1


async def test_seed_refuses_a_database_that_already_holds_events(
    settings: Settings, admin: asyncpg.Pool, client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    await client.post("/v1/events", json=event(), headers=auth(api_keys[1]))

    with pytest.raises(SeedError, match="already holds"):
        await seed(settings.admin_database_url, rows=ROWS, tenants=TENANTS, days=90, jobs=4)

    assert await admin.fetchval("SELECT count(*) FROM usage_events") == 1

from datetime import UTC, datetime, timedelta

import asyncpg
from asyncpg.pool import PoolConnectionProxy


async def _partition_bounds(conn: PoolConnectionProxy) -> list[tuple[str, str]]:
    rows = await conn.fetch(
        "SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) AS bounds"
        " FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid"
        " WHERE i.inhparent = 'usage_events'::regclass ORDER BY c.relname"
    )
    return [(row["relname"], row["bounds"]) for row in rows]


async def test_migration_creates_weekly_partitions_covering_retention_and_lookahead(
    admin: asyncpg.Pool,
) -> None:
    now = datetime.now(UTC)
    for moment in (now - timedelta(days=90), now, now + timedelta(days=13)):
        assert (
            await admin.fetchval(
                "SELECT count(*) FROM pg_inherits i"
                " WHERE i.inhparent = 'usage_events'::regclass"
                " AND i.inhrelid::regclass::text"
                " = 'usage_events_' || to_char($1::timestamptz AT TIME ZONE 'UTC', 'IYYY\"w\"IW')",
                moment,
            )
            == 1
        ), f"no partition for {moment}"


async def test_ensure_usage_partitions_is_idempotent_and_monday_aligned(
    admin: asyncpg.Pool,
) -> None:
    async with admin.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            created = await conn.fetchval(
                "SELECT ensure_usage_partitions('2031-01-08T10:00Z', '2031-01-20T00:00:01Z')"
            )
            created_again = await conn.fetchval(
                "SELECT ensure_usage_partitions('2031-01-08T10:00Z', '2031-01-20T00:00:01Z')"
            )
            bounds = dict(await _partition_bounds(conn))
        finally:
            await transaction.rollback()

    assert (created, created_again) == (3, 0)
    assert bounds["usage_events_2031w02"] == (
        "FOR VALUES FROM ('2031-01-06 00:00:00+00') TO ('2031-01-13 00:00:00+00')"
    )
    assert {"usage_events_2031w03", "usage_events_2031w04"} <= bounds.keys()

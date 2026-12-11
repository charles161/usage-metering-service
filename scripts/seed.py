"""Load a synthetic usage history, generated entirely inside PostgreSQL.

    python -m scripts.seed --rows 50000000 --tenants 1000

Each weekly partition is built as a standalone table (no indexes, no tuple routing), indexed after
the load, attached to `usage_events`, and aggregated once into `usage_hourly`. Partitions are
processed in parallel. The target database must hold no events, and nothing should be ingesting
while it runs: the weeks being rebuilt are briefly without a partition.
"""

import argparse
import asyncio
import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Final

import asyncpg

from app.migrate import seed_demo_tenants

# Share of all events produced by the top 1% of tenants, the next 9%, and the remaining 90%.
ENTERPRISE_SHARE: Final = 0.40
GROWTH_SHARE: Final = 0.35
# Within a tier, tenant rank r in [0, 1) is drawn as u^1.5: the first tenant of ten gets ~22%.
RANK_SKEW: Final = 1.5

#   $1 first id - 1   $2 rows   $3 start   $4 span in microseconds
#   $5 enterprise tenants   $6 growth tenants   $7 starter tenants
GENERATE_EVENTS: Final = f"""
INSERT INTO {{partition}} (id, tenant_id, metric_id, quantity, event_id, occurred_at)
SELECT $1 + n,
       tenant_id,
       metric_id,
       CASE metric_id
           WHEN 1 THEN 1000 + floor(size * 599000)
           WHEN 2 THEN 500 + floor(size * 119500)
           WHEN 3 THEN 50 + floor(size * 7950)
           ELSE 20 + floor(size * 1980)
       END::bigint,
       md5('usage-metering-seed:' || ($1 + n))::uuid,
       $3::timestamptz + floor(position * $4) * interval '1 microsecond'
FROM (
    SELECT n,
           CASE
               WHEN tier < {ENTERPRISE_SHARE} THEN 1 + floor($5 * power(tenant_rank, {RANK_SKEW}))
               WHEN tier < {ENTERPRISE_SHARE + GROWTH_SHARE}
                   THEN 1 + $5 + floor($6 * power(tenant_rank, {RANK_SKEW}))
               ELSE 1 + $5 + $6 + floor($7 * power(tenant_rank, {RANK_SKEW}))
           END::int AS tenant_id,
           (1 + floor(random() * 4))::smallint AS metric_id,
           random() AS size,
           random() AS position
    FROM (
        SELECT n, random() AS tier, random() AS tenant_rank
        FROM generate_series(1, $2::bigint) AS n
    ) AS draws
) AS shaped
"""

# Ordered by hour first, the way the compactor fills the table over time, so read benchmarks see
# the heap layout of an organically grown rollup rather than one conveniently clustered by tenant.
BUILD_ROLLUP: Final = """
INSERT INTO usage_hourly (tenant_id, metric_id, bucket_hour, quantity_sum, event_count)
SELECT tenant_id,
       metric_id,
       date_bin('1 hour', occurred_at, TIMESTAMPTZ '2000-01-01 00:00:00+00') AS bucket_hour,
       SUM(quantity),
       COUNT(*)
FROM {partition}
GROUP BY tenant_id, metric_id, bucket_hour
ORDER BY bucket_hour, tenant_id, metric_id
"""


class SeedError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class PartitionLoad:
    name: str
    lower: datetime
    upper: datetime
    data_start: datetime
    data_end: datetime
    first_id: int
    rows: int


@dataclass(frozen=True, slots=True)
class TenantTiers:
    enterprise: int
    growth: int
    starter: int

    @classmethod
    def split(cls, tenants: int) -> "TenantTiers":
        enterprise = -(-tenants // 100)
        growth = -(-tenants // 10) - enterprise
        return cls(enterprise, growth, tenants - enterprise - growth)


async def _plan_loads(conn: asyncpg.Connection, rows: int, days: int) -> list[PartitionLoad]:
    """Split `rows` across the weekly partitions of the last `days` days, in proportion to time."""
    weeks = await conn.fetch(
        """
        WITH bounds AS (
            SELECT date_trunc('hour', now()) - make_interval(days => $1) AS seed_start,
                   date_trunc('hour', now()) AS seed_end
        )
        SELECT 'usage_events_' || to_char(week AT TIME ZONE 'UTC', 'IYYY"w"IW') AS name,
               week AS lower,
               week + interval '168 hours' AS upper,
               greatest(week, seed_start) AS data_start,
               least(week + interval '168 hours', seed_end) AS data_end
        FROM bounds,
             generate_series(
                 date_trunc('week', seed_start, 'UTC'),
                 seed_end - interval '1 microsecond',
                 interval '168 hours'
             ) AS week
        ORDER BY week
        """,
        days,
    )
    total_span = sum((week["data_end"] - week["data_start"]).total_seconds() for week in weeks)
    loads: list[PartitionLoad] = []
    elapsed_span = 0.0
    assigned = 0
    for week in weeks:
        elapsed_span += (week["data_end"] - week["data_start"]).total_seconds()
        upto = round(rows * elapsed_span / total_span)
        loads.append(PartitionLoad(**week, first_id=assigned + 1, rows=upto - assigned))
        assigned = upto
    return loads


async def _swap_in_empty_standalone_tables(
    conn: asyncpg.Connection, loads: list[PartitionLoad]
) -> None:
    async with conn.transaction():
        if await conn.fetchval(
            "SELECT EXISTS (SELECT FROM usage_events) OR EXISTS (SELECT FROM usage_hourly)"
            " OR EXISTS (SELECT FROM usage_hourly_deltas)"
        ):
            raise SeedError(
                "the database already holds events; seed an empty one (docker compose down -v)"
            )
        for load in loads:
            await conn.execute(f"DROP TABLE IF EXISTS {load.name}")
            await conn.execute(
                f"CREATE TABLE {load.name}"
                " (LIKE usage_events INCLUDING DEFAULTS INCLUDING CONSTRAINTS)"
            )


async def _load_partition(
    dsn: str, load: PartitionLoad, tiers: TenantTiers, seed_value: float
) -> None:
    name = load.name
    span_microseconds = (load.data_end - load.data_start).total_seconds() * 1_000_000
    conn = await asyncpg.connect(dsn, server_settings={"timezone": "UTC"})
    try:
        await conn.execute("SET synchronous_commit = off")
        await conn.execute("SELECT setseed($1)", seed_value)
        await conn.execute(
            GENERATE_EVENTS.format(partition=name),
            load.first_id - 1,
            load.rows,
            load.data_start,
            span_microseconds,
            tiers.enterprise,
            tiers.growth,
            tiers.starter,
        )
        # The same constraint and index the parent defines, so ATTACH adopts them instead of
        # building its own, and a CHECK matching the bounds so ATTACH skips its validation scan.
        await conn.execute(
            f"ALTER TABLE {name} ADD CONSTRAINT {name}_tenant_id_event_id_occurred_at_key"
            " UNIQUE (tenant_id, event_id, occurred_at)"
        )
        await conn.execute(
            f"CREATE INDEX {name}_tenant_id_occurred_at_id_idx"
            f" ON {name} (tenant_id, occurred_at DESC, id DESC)"
        )
        await conn.execute(
            f"ALTER TABLE {name} ADD CONSTRAINT {name}_bounds"
            f" CHECK (occurred_at >= '{load.lower.isoformat()}'"
            f" AND occurred_at < '{load.upper.isoformat()}')"
        )
        await conn.execute(
            f"ALTER TABLE usage_events ATTACH PARTITION {name}"
            f" FOR VALUES FROM ('{load.lower.isoformat()}') TO ('{load.upper.isoformat()}')"
        )
        await conn.execute(f"ALTER TABLE {name} DROP CONSTRAINT {name}_bounds")
        await conn.execute(BUILD_ROLLUP.format(partition=name))
        await conn.execute(f"VACUUM (ANALYZE) {name}")
    finally:
        await conn.close()


async def seed(admin_dsn: str, rows: int, tenants: int, days: int, jobs: int) -> None:
    conn = await asyncpg.connect(admin_dsn, server_settings={"timezone": "UTC"})
    try:
        await seed_demo_tenants(conn, tenants)
        loads = await _plan_loads(conn, rows, days)
        await _swap_in_empty_standalone_tables(conn, loads)

        tiers = TenantTiers.split(tenants)
        slots = asyncio.Semaphore(jobs)

        async def run(index: int, load: PartitionLoad) -> None:
            async with slots:
                started = time.perf_counter()
                await _load_partition(admin_dsn, load, tiers, seed_value=index / len(loads))
                elapsed = time.perf_counter() - started
                print(f"  {load.name}: {load.rows:>11,} rows in {elapsed:5.1f}s", flush=True)

        async with asyncio.TaskGroup() as tasks:
            for index, load in enumerate(loads):
                tasks.create_task(run(index, load))

        await conn.execute("SELECT setval(pg_get_serial_sequence('usage_events', 'id'), $1)", rows)
        await conn.execute("VACUUM (ANALYZE) usage_hourly")
        await conn.execute("ANALYZE usage_events")
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rows", type=int, default=50_000_000)
    parser.add_argument("--tenants", type=int, default=1000)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--jobs", type=int, default=6, help="partitions loaded in parallel")
    args = parser.parse_args()

    started = time.perf_counter()
    print(f"Seeding {args.rows:,} events for {args.tenants:,} tenants over {args.days} days")
    asyncio.run(
        seed(os.environ["ADMIN_DATABASE_URL"], args.rows, args.tenants, args.days, args.jobs)
    )
    elapsed = time.perf_counter() - started
    print(f"Done in {elapsed:.1f}s ({args.rows / elapsed:,.0f} rows/s)")


if __name__ == "__main__":
    main()

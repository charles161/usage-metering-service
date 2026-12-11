import asyncio
import logging
from typing import Final

import asyncpg

from app.config import Settings
from app.migrate import ensure_partitions

logger = logging.getLogger(__name__)

COMPACTOR_LOCK_KEY: Final = 7_203_002

# Deleting the deltas and adding them to the rollup is one statement in one transaction. A reader
# that sums `usage_hourly UNION ALL usage_hourly_deltas` in a single statement therefore sees each
# delta in exactly one of the two tables: its snapshot is either before this commit or after it.
# Deltas committed after this statement's snapshot are simply left for the next pass.
COMPACT_BATCH: Final = """
WITH drained AS (
    DELETE FROM usage_hourly_deltas
    WHERE delta_id IN (SELECT delta_id FROM usage_hourly_deltas ORDER BY delta_id LIMIT $1)
    RETURNING tenant_id, metric_id, bucket_hour, quantity_sum, event_count
), folded AS (
    INSERT INTO usage_hourly (tenant_id, metric_id, bucket_hour, quantity_sum, event_count)
    SELECT tenant_id, metric_id, bucket_hour, SUM(quantity_sum), SUM(event_count)
    FROM drained
    GROUP BY tenant_id, bucket_hour, metric_id
    ORDER BY tenant_id, bucket_hour, metric_id
    ON CONFLICT (tenant_id, bucket_hour, metric_id) DO UPDATE
    SET quantity_sum = usage_hourly.quantity_sum + EXCLUDED.quantity_sum,
        event_count = usage_hourly.event_count + EXCLUDED.event_count
)
SELECT COUNT(*) FROM drained
"""


async def compact(pool: asyncpg.Pool, batch_size: int) -> int:
    """Fold every pending delta into `usage_hourly`, `batch_size` at a time.

    Returns the number of deltas folded. A transaction-scoped advisory lock keeps this to one
    compactor across all API workers; a worker that does not get the lock does nothing.
    """
    total = 0
    while True:
        async with pool.acquire() as conn, conn.transaction():
            if not await conn.fetchval("SELECT pg_try_advisory_xact_lock($1)", COMPACTOR_LOCK_KEY):
                return total
            drained: int = await conn.fetchval(COMPACT_BATCH, batch_size)
        total += drained
        if drained < batch_size:
            return total


async def run_compactor(pool: asyncpg.Pool, settings: Settings) -> None:
    """Compact on a fixed interval, and keep upcoming partitions in place, until cancelled."""
    loop = asyncio.get_running_loop()
    next_partition_check = loop.time()
    while True:
        try:
            if loop.time() >= next_partition_check:
                await ensure_partitions(pool, settings)
                next_partition_check = loop.time() + settings.partition_check_interval_seconds
            await compact(pool, settings.compactor_batch_size)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            logger.exception("compactor pass failed; retrying next interval")
        await asyncio.sleep(settings.compactor_interval_seconds)

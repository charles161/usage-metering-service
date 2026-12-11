import asyncio

import asyncpg
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from app.deps import State

router = APIRouter(tags=["health"])

HEALTH_TIMEOUT_SECONDS = 2.0


class PoolStats(BaseModel):
    size: int
    idle: int
    max_size: int


class CompactionLag(BaseModel):
    pending_deltas: int
    oldest_pending_seconds: float


class HealthResponse(BaseModel):
    status: str
    pools: dict[str, PoolStats]
    compaction: CompactionLag


def _pool_stats(pool: asyncpg.Pool) -> PoolStats:
    return PoolStats(size=pool.get_size(), idle=pool.get_idle_size(), max_size=pool.get_max_size())


@router.get("/health")
async def health(state: State) -> HealthResponse:
    pools = state.pools
    try:
        async with asyncio.timeout(HEALTH_TIMEOUT_SECONDS):
            await pools.app.fetchval("SELECT 1")
            (lag,) = await pools.admin.fetch(
                "SELECT count(*) AS pending_deltas,"
                " COALESCE(EXTRACT(EPOCH FROM now() - min(created_at)), 0)::float8"
                " AS oldest_pending_seconds"
                " FROM usage_hourly_deltas"
            )
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as error:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "database unavailable") from error
    return HealthResponse(
        status="ok",
        pools={"app": _pool_stats(pools.app), "admin": _pool_stats(pools.admin)},
        compaction=CompactionLag(**lag),
    )

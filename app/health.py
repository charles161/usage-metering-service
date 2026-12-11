import asyncio

import asyncpg
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from app.state import State

router = APIRouter(tags=["health"])

HEALTH_TIMEOUT_SECONDS = 2.0


class PoolStats(BaseModel):
    size: int
    idle: int
    max_size: int


class HealthResponse(BaseModel):
    status: str
    pools: dict[str, PoolStats]


def _pool_stats(pool: asyncpg.Pool) -> PoolStats:
    return PoolStats(size=pool.get_size(), idle=pool.get_idle_size(), max_size=pool.get_max_size())


@router.get("/health")
async def health(state: State) -> HealthResponse:
    pools = state.pools
    try:
        async with asyncio.timeout(HEALTH_TIMEOUT_SECONDS):
            await pools.app.fetchval("SELECT 1")
            await pools.admin.fetchval("SELECT 1")
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as error:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "database unavailable") from error
    return HealthResponse(
        status="ok",
        pools={"app": _pool_stats(pools.app), "admin": _pool_stats(pools.admin)},
    )

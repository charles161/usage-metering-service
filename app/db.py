import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import asyncpg
from asyncpg.pool import PoolConnectionProxy

from app.config import Settings


@dataclass(frozen=True, slots=True)
class Pools:
    """`app` connects as the RLS-bound `app_user`; `admin` is for migrations and the compactor."""

    app: asyncpg.Pool
    admin: asyncpg.Pool

    async def close(self) -> None:
        await self.app.close()
        await self.admin.close()


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def open_pools(settings: Settings) -> Pools:
    server_settings = {"timezone": "UTC", "application_name": "usage-metering-api"}
    app = await asyncpg.create_pool(
        settings.app_database_url,
        min_size=settings.app_pool_min_size,
        max_size=settings.app_pool_max_size,
        init=_init_connection,
        server_settings=server_settings,
    )
    admin = await asyncpg.create_pool(
        settings.admin_database_url,
        min_size=1,
        max_size=settings.admin_pool_max_size,
        server_settings=server_settings,
    )
    return Pools(app=app, admin=admin)


@asynccontextmanager
async def tenant_transaction(
    pool: asyncpg.Pool, tenant_id: int
) -> AsyncIterator[PoolConnectionProxy]:
    """Yield a connection inside a transaction that row-level security scopes to one tenant.

    The setting is transaction-local, so it cannot leak to the next user of a pooled connection.
    """
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT set_config('app.current_tenant_id', $1, true)", str(tenant_id))
        yield conn

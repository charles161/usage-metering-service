"""Apply `sql/*.sql` once each, in filename order. Run as `python -m app.migrate`."""

import asyncio
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

from app.config import Settings

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"
DEMO_TENANTS_SQL = SQL_DIR / "dev" / "demo_tenants.sql"
MIGRATION_LOCK_KEY = 7_203_001


async def _apply_pending(conn: asyncpg.Connection) -> None:
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )
    applied = {row["version"] for row in await conn.fetch("SELECT version FROM schema_migrations")}
    for path in sorted(SQL_DIR.glob("*.sql")):
        if path.name not in applied:
            async with conn.transaction():
                await conn.execute(path.read_text())
                await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", path.name)


async def _set_app_user_password(conn: asyncpg.Connection, app_database_url: str) -> None:
    statement = await conn.fetchval(
        "SELECT format('ALTER ROLE app_user PASSWORD %L', $1::text)",
        urlsplit(app_database_url).password,
    )
    await conn.execute(statement)


async def ensure_partitions(conn: asyncpg.Connection | asyncpg.Pool, settings: Settings) -> None:
    await conn.execute(
        "SELECT ensure_usage_partitions("
        " now() - make_interval(days => $1), now() + make_interval(days => $2))",
        settings.retention_days,
        settings.partition_lookahead_days,
    )


async def _seed_demo_tenants(conn: asyncpg.Connection, tenant_count: int) -> None:
    await conn.execute(DEMO_TENANTS_SQL.read_text())
    await conn.execute("SELECT seed_demo_tenants($1)", tenant_count)


async def migrate(settings: Settings) -> None:
    conn = await asyncpg.connect(settings.admin_database_url)
    try:
        await conn.execute("SELECT pg_advisory_lock($1)", MIGRATION_LOCK_KEY)
        await _apply_pending(conn)
        await _set_app_user_password(conn, settings.app_database_url)
        await ensure_partitions(conn, settings)
        if settings.demo_tenants > 0:
            await _seed_demo_tenants(conn, settings.demo_tenants)
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(migrate(Settings()))

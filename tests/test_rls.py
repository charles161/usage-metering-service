"""Tenant isolation is enforced by PostgreSQL itself, not by WHERE clauses in the application."""

from uuid import uuid4

import asyncpg
import pytest

from app.config import Settings
from app.db import open_pools, tenant_transaction
from tests.factories import hours_ago, insert_usage_rows

USAGE_TABLES = ("usage_events", "usage_hourly_deltas", "usage_hourly")


async def test_app_user_is_not_superuser_and_cannot_bypass_rls(app_pool: asyncpg.Pool) -> None:
    role = await app_pool.fetchrow(
        "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
    )

    assert await app_pool.fetchval("SELECT current_user") == "app_user"
    assert role is not None
    assert dict(role) == {"rolsuper": False, "rolbypassrls": False}


async def test_rls_is_enabled_and_forced_on_every_usage_table(admin: asyncpg.Pool) -> None:
    rows = await admin.fetch(
        "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class"
        " WHERE relname = ANY($1::text[])",
        list(USAGE_TABLES),
    )

    assert {row["relname"] for row in rows} == set(USAGE_TABLES)
    assert all(row["relrowsecurity"] and row["relforcerowsecurity"] for row in rows)


@pytest.mark.parametrize("table", USAGE_TABLES)
async def test_unfiltered_query_returns_only_the_current_tenants_rows(
    admin: asyncpg.Pool, app_pool: asyncpg.Pool, table: str
) -> None:
    await insert_usage_rows(admin, tenant_id=1, count=5)
    await insert_usage_rows(admin, tenant_id=2, count=7)

    async with tenant_transaction(app_pool, 1) as conn:
        seen_as_tenant_1 = await conn.fetch(f"SELECT tenant_id FROM {table}")
    async with tenant_transaction(app_pool, 2) as conn:
        seen_as_tenant_2 = await conn.fetch(f"SELECT tenant_id FROM {table}")

    assert [row["tenant_id"] for row in seen_as_tenant_1] == [1] * 5
    assert [row["tenant_id"] for row in seen_as_tenant_2] == [2] * 7


@pytest.mark.parametrize("table", USAGE_TABLES)
async def test_no_rows_are_visible_without_a_tenant_context(
    admin: asyncpg.Pool, app_pool: asyncpg.Pool, table: str
) -> None:
    await insert_usage_rows(admin, tenant_id=1, count=3)

    assert await app_pool.fetchval(f"SELECT count(*) FROM {table}") == 0


async def test_tenant_context_ends_with_the_transaction(
    admin: asyncpg.Pool, app_pool: asyncpg.Pool
) -> None:
    await insert_usage_rows(admin, tenant_id=1, count=3)

    async with app_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant_id', '1', true)")
            assert await conn.fetchval("SELECT count(*) FROM usage_events") == 3
        assert await conn.fetchval("SELECT count(*) FROM usage_events") == 0


async def test_abandoned_transaction_does_not_leak_its_tenant_to_the_next_borrower(
    admin: asyncpg.Pool, settings: Settings
) -> None:
    await insert_usage_rows(admin, tenant_id=1, count=3)
    pools = await open_pools(
        settings.model_copy(update={"app_pool_min_size": 1, "app_pool_max_size": 1})
    )
    try:
        async with pools.app.acquire() as conn:
            await conn.execute("BEGIN")
            await conn.execute("SELECT set_config('app.current_tenant_id', '1', true)")
            assert await conn.fetchval("SELECT count(*) FROM usage_events") == 3

        async with pools.app.acquire() as same_connection:
            in_transaction = same_connection.is_in_transaction()
            visible = await same_connection.fetchval("SELECT count(*) FROM usage_events")
    finally:
        await pools.close()

    assert (in_transaction, visible) == (False, 0)


async def test_writing_another_tenants_event_is_rejected(app_pool: asyncpg.Pool) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
        async with tenant_transaction(app_pool, 1) as conn:
            await conn.execute(
                "INSERT INTO usage_events (tenant_id, metric_id, quantity, event_id, occurred_at)"
                " VALUES (2, 1, 10, $1, $2)",
                uuid4(),
                hours_ago(1),
            )


async def test_writing_another_tenants_delta_is_rejected(app_pool: asyncpg.Pool) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
        async with tenant_transaction(app_pool, 1) as conn:
            await conn.execute(
                "INSERT INTO usage_hourly_deltas"
                " (tenant_id, metric_id, bucket_hour, quantity_sum, event_count)"
                " VALUES (2, 1, date_trunc('hour', now()), 10, 1)"
            )


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM tenants",
        "UPDATE usage_events SET quantity = 1",
        "DELETE FROM usage_events",
        "INSERT INTO usage_hourly VALUES (1, 1, now(), 1, 1)",
        "DELETE FROM usage_hourly_deltas",
    ],
)
async def test_app_user_holds_only_the_privileges_the_api_needs(
    app_pool: asyncpg.Pool, statement: str
) -> None:
    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
        async with tenant_transaction(app_pool, 1) as conn:
            await conn.execute(statement)


async def test_app_user_cannot_switch_row_security_off(app_pool: asyncpg.Pool) -> None:
    async with app_pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        await conn.execute("SET LOCAL row_security = off")
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
            await conn.fetch("SELECT * FROM usage_events")
        await transaction.rollback()


async def test_partitions_cannot_be_read_directly_to_sidestep_the_policy(
    admin: asyncpg.Pool, app_pool: asyncpg.Pool
) -> None:
    partition = await admin.fetchval(
        "SELECT inhrelid::regclass::text FROM pg_inherits"
        " WHERE inhparent = 'usage_events'::regclass LIMIT 1"
    )

    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="permission denied"):
        await app_pool.fetch(f"SELECT * FROM {partition}")

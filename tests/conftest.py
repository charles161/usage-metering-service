import os
from collections.abc import AsyncIterator
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import httpx
import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI

from app.config import Settings
from app.main import create_app
from app.migrate import migrate

TEST_DATABASE = "metering_test"
DEMO_TENANTS = 3


def _on_database(dsn: str, database: str) -> str:
    return urlunsplit(urlsplit(dsn)._replace(path=f"/{database}"))


@pytest.fixture(scope="session")
def settings() -> Settings:
    admin = os.environ.get("ADMIN_DATABASE_URL", "postgresql://postgres:postgres@127.0.0.1:5432/x")
    app = os.environ.get("APP_DATABASE_URL", "postgresql://app_user:app_user@127.0.0.1:5432/x")
    return Settings(
        admin_database_url=_on_database(admin, TEST_DATABASE),
        app_database_url=_on_database(app, TEST_DATABASE),
        compactor_enabled=False,
        demo_tenants=DEMO_TENANTS,
    )


@pytest.fixture(scope="session")
async def database(settings: Settings) -> None:
    maintenance = await asyncpg.connect(_on_database(settings.admin_database_url, "postgres"))
    try:
        await maintenance.execute(f"DROP DATABASE IF EXISTS {TEST_DATABASE} WITH (FORCE)")
        await maintenance.execute(f"CREATE DATABASE {TEST_DATABASE}")
    finally:
        await maintenance.close()
    await migrate(settings)


@pytest.fixture(scope="session")
async def app(settings: Settings, database: None) -> AsyncIterator[FastAPI]:
    application = create_app(settings)
    async with LifespanManager(application):
        yield application


@pytest.fixture(scope="session")
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


@pytest.fixture(scope="session")
async def app_pool(app: FastAPI) -> asyncpg.Pool:
    """The API's own `app_user` pool: non-superuser, NOBYPASSRLS."""
    pool: asyncpg.Pool = app.state.ctx.pools.app
    return pool


@pytest.fixture(scope="session")
async def admin(settings: Settings, database: None) -> AsyncIterator[asyncpg.Pool]:
    async with asyncpg.create_pool(
        settings.admin_database_url, min_size=1, max_size=4, server_settings={"timezone": "UTC"}
    ) as pool:
        yield pool


@pytest.fixture(autouse=True)
async def clean_usage_tables(admin: asyncpg.Pool) -> None:
    await admin.execute("TRUNCATE usage_events, usage_hourly_deltas, usage_hourly RESTART IDENTITY")


@pytest.fixture(scope="session")
async def api_keys(admin: asyncpg.Pool) -> dict[int, str]:
    rows = await admin.fetch("SELECT id, demo_api_key(id) AS api_key FROM tenants")
    return {row["id"]: row["api_key"] for row in rows}

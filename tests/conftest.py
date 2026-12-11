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
async def admin(settings: Settings, database: None) -> AsyncIterator[asyncpg.Pool]:
    async with asyncpg.create_pool(settings.admin_database_url, min_size=1, max_size=4) as pool:
        yield pool

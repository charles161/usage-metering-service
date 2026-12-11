from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import health
from app.config import Settings
from app.db import open_pools
from app.state import AppState


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pools = await open_pools(resolved)
        app.state.ctx = AppState(settings=resolved, pools=pools)
        try:
            yield
        finally:
            await pools.close()

    app = FastAPI(title="Usage Metering Service", version="0.1.0", lifespan=lifespan)
    app.include_router(health.router)
    return app

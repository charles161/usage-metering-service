import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import health, ingest, usage
from app.auth import ApiKeyAuthenticator, TtlCache
from app.compactor import run_compactor
from app.config import Settings
from app.db import open_pools
from app.deps import AppState


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pools = await open_pools(resolved)
        cache: TtlCache[bytes, int] = TtlCache(
            resolved.api_key_cache_ttl_seconds, resolved.api_key_cache_max_size
        )
        app.state.ctx = AppState(
            settings=resolved, pools=pools, authenticator=ApiKeyAuthenticator(pools.app, cache)
        )
        compactor = (
            asyncio.create_task(run_compactor(pools.admin, resolved))
            if resolved.compactor_enabled
            else None
        )
        try:
            yield
        finally:
            if compactor is not None:
                compactor.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await compactor
            await pools.close()

    app = FastAPI(title="Usage Metering Service", version="0.1.0", lifespan=lifespan)
    app.include_router(health.router)
    app.include_router(ingest.router)
    app.include_router(usage.router)
    return app

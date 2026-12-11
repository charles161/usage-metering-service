from dataclasses import dataclass
from typing import Annotated, cast

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader

from app.auth import ApiKeyAuthenticator
from app.config import Settings
from app.db import Pools


@dataclass(frozen=True, slots=True)
class AppState:
    settings: Settings
    pools: Pools
    authenticator: ApiKeyAuthenticator


def _app_state(request: Request) -> AppState:
    return cast(AppState, request.app.state.ctx)


State = Annotated[AppState, Depends(_app_state)]

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


async def _authenticated_tenant_id(
    state: State, api_key: Annotated[str | None, Security(_api_key_header)]
) -> int:
    tenant_id = await state.authenticator.tenant_id(api_key) if api_key else None
    if tenant_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or invalid API key")
    return tenant_id


# The only source of a request's tenant. Nothing in a body, path or query string can change it.
TenantId = Annotated[int, Depends(_authenticated_tenant_id)]

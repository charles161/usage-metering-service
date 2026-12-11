from dataclasses import dataclass
from typing import Annotated, cast

from fastapi import Depends, Request

from app.config import Settings
from app.db import Pools


@dataclass(frozen=True, slots=True)
class AppState:
    settings: Settings
    pools: Pools


def _app_state(request: Request) -> AppState:
    return cast(AppState, request.app.state.ctx)


State = Annotated[AppState, Depends(_app_state)]

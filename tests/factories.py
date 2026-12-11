"""Direct-to-table fixtures, written as the admin role (bypasses RLS)."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import asyncpg


def hours_ago(hours: float) -> datetime:
    return datetime.now(UTC) - timedelta(hours=hours)


def event(**overrides: Any) -> dict[str, Any]:
    """A valid event payload for POST /v1/events."""
    payload: dict[str, Any] = {
        "event_id": str(uuid4()),
        "metric": "llm_tokens",
        "quantity": 100,
        "occurred_at": hours_ago(1).isoformat(),
    }
    return payload | overrides


def auth(api_key: str) -> dict[str, str]:
    return {"X-API-Key": api_key}


async def insert_usage_rows(admin: asyncpg.Pool, tenant_id: int, count: int) -> None:
    """Put `count` rows for a tenant into each of the three usage tables."""
    bucket = hours_ago(2).replace(minute=0, second=0, microsecond=0)
    async with admin.acquire() as conn, conn.transaction():
        await conn.executemany(
            "INSERT INTO usage_events (tenant_id, metric_id, quantity, event_id, occurred_at)"
            " VALUES ($1, 1, 10, $2, $3)",
            [(tenant_id, uuid4(), bucket + timedelta(seconds=n)) for n in range(count)],
        )
        await conn.executemany(
            "INSERT INTO usage_hourly_deltas"
            " (tenant_id, metric_id, bucket_hour, quantity_sum, event_count)"
            " VALUES ($1, 1, $2, 10, 1)",
            [(tenant_id, bucket)] * count,
        )
        await conn.executemany(
            "INSERT INTO usage_hourly"
            " (tenant_id, metric_id, bucket_hour, quantity_sum, event_count)"
            " VALUES ($1, 1, $2, 10, 1)",
            [(tenant_id, bucket - timedelta(hours=n)) for n in range(count)],
        )

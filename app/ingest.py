from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from fastapi import APIRouter, HTTPException, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue

from app.config import Settings
from app.db import tenant_transaction
from app.deps import State, TenantId
from app.metrics import METRIC_IDS, Metric

router = APIRouter(prefix="/v1/events", tags=["ingest"])

MAX_BATCH_EVENTS: Final = 1000
MAX_QUANTITY: Final = 10**12

# One statement, one snapshot: the events and their hourly deltas commit together or not at all.
# A duplicate (same tenant, event_id and occurred_at) is skipped by ON CONFLICT, returns no row
# from `inserted`, and therefore contributes nothing to the delta. Both inserts are append-only.
# Sorting by the unique key gives concurrent overlapping batches one lock order, so they queue
# instead of deadlocking.
INSERT_EVENTS: Final = """
WITH incoming AS (
    SELECT *
    FROM unnest($2::smallint[], $3::bigint[], $4::uuid[], $5::timestamptz[], $6::jsonb[])
        AS t (metric_id, quantity, event_id, occurred_at, metadata)
), inserted AS (
    INSERT INTO usage_events (tenant_id, metric_id, quantity, event_id, occurred_at, metadata)
    SELECT $1, metric_id, quantity, event_id, occurred_at, metadata
    FROM incoming
    ORDER BY event_id, occurred_at
    ON CONFLICT (tenant_id, event_id, occurred_at) DO NOTHING
    RETURNING metric_id,
              date_bin('1 hour', occurred_at, TIMESTAMPTZ '2000-01-01 00:00:00+00') AS bucket_hour,
              quantity
), delta AS (
    INSERT INTO usage_hourly_deltas (tenant_id, metric_id, bucket_hour, quantity_sum, event_count)
    SELECT $1, metric_id, bucket_hour, SUM(quantity), COUNT(*)
    FROM inserted
    GROUP BY metric_id, bucket_hour
)
SELECT COUNT(*) FROM inserted
"""


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID = Field(description="Client-generated idempotency key.")
    metric: Metric
    quantity: int = Field(gt=0, le=MAX_QUANTITY, description="Whole units of the metric.")
    occurred_at: AwareDatetime
    metadata: dict[str, JsonValue] | None = None


class EventBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[Event] = Field(min_length=1, max_length=MAX_BATCH_EVENTS)


class IngestResult(BaseModel):
    received: int
    accepted: int
    duplicates: int


type Location = tuple[str | int, ...]


def _reject_events_outside_window(
    located_events: Iterable[tuple[Location, Event]], settings: Settings
) -> None:
    now = datetime.now(UTC)
    earliest = now - timedelta(days=settings.retention_days)
    latest = now + timedelta(seconds=settings.max_future_skew_seconds)
    errors = [
        {
            "type": "occurred_at_out_of_range",
            "loc": [*location, "occurred_at"],
            "msg": f"occurred_at must be between {earliest.isoformat()} and {latest.isoformat()}",
        }
        for location, event in located_events
        if not earliest <= event.occurred_at <= latest
    ]
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, errors)


async def _record(state: State, tenant_id: int, events: list[Event]) -> IngestResult:
    async with tenant_transaction(state.pools.app, tenant_id) as conn:
        accepted: int = await conn.fetchval(
            INSERT_EVENTS,
            tenant_id,
            [METRIC_IDS[event.metric] for event in events],
            [event.quantity for event in events],
            [event.event_id for event in events],
            [event.occurred_at for event in events],
            [event.metadata for event in events],
        )
    return IngestResult(received=len(events), accepted=accepted, duplicates=len(events) - accepted)


@router.post("")
async def record_event(event: Event, tenant_id: TenantId, state: State) -> IngestResult:
    _reject_events_outside_window([(("body",), event)], state.settings)
    return await _record(state, tenant_id, [event])


@router.post("/batch")
async def record_event_batch(batch: EventBatch, tenant_id: TenantId, state: State) -> IngestResult:
    _reject_events_outside_window(
        ((("body", "events", index), event) for index, event in enumerate(batch.events)),
        state.settings,
    )
    return await _record(state, tenant_id, batch.events)

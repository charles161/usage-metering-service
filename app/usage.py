from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import AwareDatetime, BaseModel, Field, JsonValue

from app.cursor import EventCursor
from app.db import tenant_transaction
from app.deps import State, TenantId
from app.metrics import METRIC_IDS, Metric

router = APIRouter(prefix="/v1/usage", tags=["usage"])

METRIC_NAMES: Final = {metric_id: metric for metric, metric_id in METRIC_IDS.items()}
BUCKET_WIDTH: Final = {"hour": timedelta(hours=1), "day": timedelta(days=1)}
MAX_TIMESERIES_SPAN: Final = {"hour": timedelta(days=31), "day": timedelta(days=366)}

# Exact for any [from, to): whole hours come from the rollup plus not-yet-compacted deltas, and
# the partial hour at each end comes from the raw events of that hour. It is one statement, so
# all four sources are read from the same snapshot (see app/compactor.py). Each source is
# aggregated before the join, which keeps thousands of rollup rows out of the join.
#   $1 tenant   $2 from   $3 first whole hour   $4 end of last whole hour   $5 to   $6 metric
SUMMARY: Final = """
SELECT m.name AS metric,
       m.unit,
       COALESCE(SUM(u.quantity), 0)::bigint AS total_quantity,
       COALESCE(SUM(u.events), 0)::bigint AS event_count
FROM metrics m
LEFT JOIN (
    SELECT metric_id, SUM(quantity_sum) AS quantity, SUM(event_count) AS events
    FROM usage_hourly
    WHERE tenant_id = $1 AND bucket_hour >= $3 AND bucket_hour < $4
    GROUP BY metric_id
    UNION ALL
    SELECT metric_id, SUM(quantity_sum), SUM(event_count)
    FROM usage_hourly_deltas
    WHERE tenant_id = $1 AND bucket_hour >= $3 AND bucket_hour < $4
    GROUP BY metric_id
    UNION ALL
    SELECT metric_id, SUM(quantity), COUNT(*)
    FROM usage_events
    WHERE tenant_id = $1 AND occurred_at >= $2 AND occurred_at < $3
    GROUP BY metric_id
    UNION ALL
    SELECT metric_id, SUM(quantity), COUNT(*)
    FROM usage_events
    WHERE tenant_id = $1 AND occurred_at >= $4 AND occurred_at < $5
    GROUP BY metric_id
) u ON u.metric_id = m.id
WHERE $6::smallint IS NULL OR m.id = $6
GROUP BY m.id
ORDER BY m.id
"""

# Aggregates by metric_id and leaves the name lookup to the caller: joining `metrics` first made
# the 90-day query three times slower. date_bin is plain integer arithmetic from a UTC origin, so
# buckets do not depend on the session time zone.
#   $1 tenant   $2 from   $3 to   $4 metric   $5 bucket width
TIMESERIES: Final = """
SELECT date_bin($5::interval, bucket_hour, TIMESTAMPTZ '2000-01-01 00:00:00+00') AS bucket,
       metric_id,
       SUM(quantity_sum)::bigint AS total_quantity,
       SUM(event_count)::bigint AS event_count
FROM (
    SELECT metric_id, bucket_hour, quantity_sum, event_count
    FROM usage_hourly
    WHERE tenant_id = $1 AND bucket_hour >= $2 AND bucket_hour < $3
    UNION ALL
    SELECT metric_id, bucket_hour, quantity_sum, event_count
    FROM usage_hourly_deltas
    WHERE tenant_id = $1 AND bucket_hour >= $2 AND bucket_hour < $3
) u
WHERE $4::smallint IS NULL OR metric_id = $4
GROUP BY bucket, metric_id
ORDER BY bucket, metric_id
"""

# Keyset pagination: no OFFSET, so page 1,000 costs the same as page 1. The plain bounds on
# occurred_at prune partitions; the row comparison positions the index scan just past the cursor.
#   $1 tenant   $2 from   $3 upper occurred_at   $4 upper id (exclusive pair)   $5 metric   $6 limit
EVENTS_PAGE: Final = """
SELECT id, event_id, metric_id, quantity, occurred_at, metadata
FROM usage_events
WHERE tenant_id = $1
  AND occurred_at >= $2
  AND occurred_at <= $3
  AND (occurred_at, id) < ($3, $4)
  AND ($5::smallint IS NULL OR metric_id = $5)
ORDER BY occurred_at DESC, id DESC
LIMIT $6
"""


@dataclass(frozen=True, slots=True)
class Window:
    """A half-open UTC interval [start, end)."""

    start: datetime
    end: datetime


def _invalid(parameter: str, message: str) -> HTTPException:
    return HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        [{"type": "invalid_parameter", "loc": ["query", parameter], "msg": message}],
    )


def _window(
    start: Annotated[AwareDatetime, Query(alias="from", description="Inclusive.")],
    end: Annotated[AwareDatetime, Query(alias="to", description="Exclusive.")],
) -> Window:
    if start >= end:
        raise _invalid("to", "`to` must be later than `from`")
    return Window(start.astimezone(UTC), end.astimezone(UTC))


WindowQuery = Annotated[Window, Depends(_window)]
MetricQuery = Annotated[Metric | None, Query(description="Restrict to one metric.")]


def _metric_id(metric: Metric | None) -> int | None:
    return None if metric is None else METRIC_IDS[metric]


def _floor_hour(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


def _whole_hours(window: Window) -> Window:
    """The largest hour-aligned interval inside `window`; empty, at `window.end`, if none fits."""
    first = _floor_hour(window.start)
    if first < window.start:
        first += timedelta(hours=1)
    last = _floor_hour(window.end)
    return Window(first, last) if first <= last else Window(window.end, window.end)


class MetricSummary(BaseModel):
    metric: Metric
    unit: str
    total_quantity: int
    event_count: int


class SummaryResponse(BaseModel):
    start: datetime = Field(serialization_alias="from")
    end: datetime = Field(serialization_alias="to")
    metrics: list[MetricSummary]


class Bucket(BaseModel):
    bucket: datetime
    metric: Metric
    total_quantity: int
    event_count: int


class TimeseriesResponse(BaseModel):
    granularity: Literal["hour", "day"]
    buckets: list[Bucket]


class UsageEvent(BaseModel):
    event_id: UUID
    metric: Metric
    quantity: int
    occurred_at: datetime
    metadata: dict[str, JsonValue] | None


class EventPage(BaseModel):
    events: list[UsageEvent]
    next_cursor: str | None


@router.get("/summary")
async def usage_summary(
    window: WindowQuery, tenant_id: TenantId, state: State, metric: MetricQuery = None
) -> SummaryResponse:
    """Total quantity and event count per metric over [from, to), exact to the microsecond."""
    whole = _whole_hours(window)
    async with tenant_transaction(state.pools.app, tenant_id) as conn:
        rows = await conn.fetch(
            SUMMARY, tenant_id, window.start, whole.start, whole.end, window.end, _metric_id(metric)
        )
    return SummaryResponse(
        start=window.start, end=window.end, metrics=[MetricSummary(**row) for row in rows]
    )


@router.get("/timeseries")
async def usage_timeseries(
    window: WindowQuery,
    granularity: Literal["hour", "day"],
    tenant_id: TenantId,
    state: State,
    metric: MetricQuery = None,
) -> TimeseriesResponse:
    """Per-metric totals in UTC hour or day buckets. Buckets with no usage are omitted."""
    if _whole_hours(window) != window:
        raise _invalid("from", "`from` and `to` must fall on a UTC hour boundary")
    if window.end - window.start > MAX_TIMESERIES_SPAN[granularity]:
        limit = MAX_TIMESERIES_SPAN[granularity].days
        raise _invalid("to", f"range for granularity={granularity} is limited to {limit} days")
    async with tenant_transaction(state.pools.app, tenant_id) as conn:
        rows = await conn.fetch(
            TIMESERIES,
            tenant_id,
            window.start,
            window.end,
            _metric_id(metric),
            BUCKET_WIDTH[granularity],
        )
    return TimeseriesResponse(
        granularity=granularity,
        buckets=[
            Bucket(
                bucket=row["bucket"],
                metric=METRIC_NAMES[row["metric_id"]],
                total_quantity=row["total_quantity"],
                event_count=row["event_count"],
            )
            for row in rows
        ],
    )


@router.get("/events")
async def usage_events(
    window: WindowQuery,
    tenant_id: TenantId,
    state: State,
    metric: MetricQuery = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    cursor: Annotated[str | None, Query(description="`next_cursor` of the previous page.")] = None,
) -> EventPage:
    """Raw events in [from, to), newest first."""
    upper = EventCursor(occurred_at=window.end, id=0)
    if cursor is not None:
        try:
            upper = min(upper, EventCursor.decode(cursor))
        except ValueError as error:
            raise _invalid("cursor", "not a cursor returned by this endpoint") from error
    async with tenant_transaction(state.pools.app, tenant_id) as conn:
        rows = await conn.fetch(
            EVENTS_PAGE,
            tenant_id,
            window.start,
            upper.occurred_at,
            upper.id,
            _metric_id(metric),
            limit + 1,
        )
    page = rows[:limit]
    return EventPage(
        events=[
            UsageEvent(
                event_id=row["event_id"],
                metric=METRIC_NAMES[row["metric_id"]],
                quantity=row["quantity"],
                occurred_at=row["occurred_at"],
                metadata=row["metadata"],
            )
            for row in page
        ],
        next_cursor=(
            EventCursor(occurred_at=page[-1]["occurred_at"], id=page[-1]["id"]).encode()
            if len(rows) > limit
            else None
        ),
    )

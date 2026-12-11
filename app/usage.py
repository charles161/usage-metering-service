from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import AwareDatetime, BaseModel, Field

from app.db import tenant_transaction
from app.deps import State, TenantId
from app.metrics import METRIC_IDS, Metric

router = APIRouter(prefix="/v1/usage", tags=["usage"])

MAX_TIMESERIES_SPAN: Final = {"hour": timedelta(days=31), "day": timedelta(days=366)}

# Exact for any [from, to): whole hours come from the rollup plus not-yet-compacted deltas, and
# the partial hour at each end comes from the raw events of that hour. It is one statement, so
# all four sources are read from the same snapshot (see app/compactor.py).
#   $1 tenant   $2 from   $3 first whole hour   $4 end of last whole hour   $5 to   $6 metric
SUMMARY: Final = """
SELECT m.name AS metric,
       m.unit,
       COALESCE(SUM(u.quantity), 0)::bigint AS total_quantity,
       COALESCE(SUM(u.events), 0)::bigint AS event_count
FROM metrics m
LEFT JOIN (
    SELECT metric_id, quantity_sum AS quantity, event_count AS events
    FROM usage_hourly
    WHERE tenant_id = $1 AND bucket_hour >= $3 AND bucket_hour < $4
    UNION ALL
    SELECT metric_id, quantity_sum, event_count
    FROM usage_hourly_deltas
    WHERE tenant_id = $1 AND bucket_hour >= $3 AND bucket_hour < $4
    UNION ALL
    SELECT metric_id, quantity, 1
    FROM usage_events
    WHERE tenant_id = $1 AND occurred_at >= $2 AND occurred_at < $3
    UNION ALL
    SELECT metric_id, quantity, 1
    FROM usage_events
    WHERE tenant_id = $1 AND occurred_at >= $4 AND occurred_at < $5
) u ON u.metric_id = m.id
WHERE $6::smallint IS NULL OR m.id = $6
GROUP BY m.id
ORDER BY m.id
"""

#   $1 tenant   $2 from   $3 to   $4 metric   $5 'hour' | 'day'
TIMESERIES: Final = """
SELECT date_trunc($5, u.bucket_hour, 'UTC') AS bucket,
       m.name AS metric,
       SUM(u.quantity_sum)::bigint AS total_quantity,
       SUM(u.event_count)::bigint AS event_count
FROM (
    SELECT metric_id, bucket_hour, quantity_sum, event_count
    FROM usage_hourly
    WHERE tenant_id = $1 AND bucket_hour >= $2 AND bucket_hour < $3
    UNION ALL
    SELECT metric_id, bucket_hour, quantity_sum, event_count
    FROM usage_hourly_deltas
    WHERE tenant_id = $1 AND bucket_hour >= $2 AND bucket_hour < $3
) u
JOIN metrics m ON m.id = u.metric_id
WHERE $4::smallint IS NULL OR u.metric_id = $4
GROUP BY bucket, m.id
ORDER BY bucket, m.id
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
            TIMESERIES, tenant_id, window.start, window.end, _metric_id(metric), granularity
        )
    return TimeseriesResponse(granularity=granularity, buckets=[Bucket(**row) for row in rows])

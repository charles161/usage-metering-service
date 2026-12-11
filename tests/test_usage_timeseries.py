from datetime import datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest

from app.compactor import compact
from tests.factories import auth, event, hours_ago

TIMESERIES_URL = "/v1/usage/timeseries"
DAY = hours_ago(24 * 5).replace(hour=0, minute=0, second=0, microsecond=0)


def _at(hours: float) -> str:
    return (DAY + timedelta(hours=hours)).isoformat()


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


async def _ingest(client: httpx.AsyncClient, api_key: str, events: list[dict[str, Any]]) -> None:
    response = await client.post("/v1/events/batch", json={"events": events}, headers=auth(api_key))
    assert response.status_code == 200, response.text


async def _timeseries(
    client: httpx.AsyncClient, api_key: str, start: datetime, end: datetime, **params: str
) -> list[dict[str, Any]]:
    response = await client.get(
        TIMESERIES_URL,
        params={"from": start.isoformat(), "to": end.isoformat(), **params},
        headers=auth(api_key),
    )
    assert response.status_code == 200, response.text
    buckets: list[dict[str, Any]] = response.json()["buckets"]
    return buckets


async def test_hourly_buckets_are_ordered_and_merge_rollup_with_pending_deltas(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    await _ingest(
        client,
        api_keys[1],
        [
            event(metric="call_ms", quantity=10, occurred_at=_at(1.1)),
            event(metric="stt_ms", quantity=3, occurred_at=_at(1.5)),
            event(metric="call_ms", quantity=20, occurred_at=_at(3.9)),
        ],
    )
    await compact(admin, batch_size=1000)
    await _ingest(client, api_keys[1], [event(metric="call_ms", quantity=5, occurred_at=_at(1.2))])

    buckets = await _timeseries(
        client, api_keys[1], DAY, DAY + timedelta(hours=6), granularity="hour"
    )

    assert buckets == [
        {
            "bucket": _iso(DAY + timedelta(hours=1)),
            "metric": "call_ms",
            "total_quantity": 15,
            "event_count": 2,
        },
        {
            "bucket": _iso(DAY + timedelta(hours=1)),
            "metric": "stt_ms",
            "total_quantity": 3,
            "event_count": 1,
        },
        {
            "bucket": _iso(DAY + timedelta(hours=3)),
            "metric": "call_ms",
            "total_quantity": 20,
            "event_count": 1,
        },
    ]


async def test_daily_buckets_are_utc_days(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    await _ingest(
        client,
        api_keys[1],
        [
            event(quantity=1, occurred_at=_at(0)),
            event(quantity=2, occurred_at=_at(23.99)),
            event(quantity=4, occurred_at=_at(24)),
            event(quantity=8, occurred_at=_at(-0.01)),
        ],
    )
    await compact(admin, batch_size=1000)

    buckets = await _timeseries(
        client,
        api_keys[1],
        DAY - timedelta(days=1),
        DAY + timedelta(days=2),
        granularity="day",
        metric="llm_tokens",
    )

    assert [(row["bucket"], row["total_quantity"], row["event_count"]) for row in buckets] == [
        (_iso(DAY - timedelta(days=1)), 8, 1),
        (_iso(DAY), 3, 2),
        (_iso(DAY + timedelta(days=1)), 4, 1),
    ]


async def test_timeseries_filters_by_metric_and_tenant(
    client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    await _ingest(
        client,
        api_keys[1],
        [
            event(metric="call_ms", quantity=10, occurred_at=_at(1)),
            event(metric="tts_chars", quantity=7, occurred_at=_at(1)),
        ],
    )
    await _ingest(client, api_keys[2], [event(metric="tts_chars", quantity=99, occurred_at=_at(1))])
    window = (DAY, DAY + timedelta(days=1))

    buckets = await _timeseries(
        client, api_keys[1], *window, granularity="hour", metric="tts_chars"
    )

    assert [(row["metric"], row["total_quantity"]) for row in buckets] == [("tts_chars", 7)]


@pytest.mark.parametrize(
    "params",
    [
        {"from": "2026-12-01T00:30:00Z", "to": "2026-12-02T00:00:00Z", "granularity": "hour"},
        {"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:01Z", "granularity": "day"},
        {"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:00Z", "granularity": "minute"},
        {"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:00Z"},
        {"from": "2026-10-01T00:00:00Z", "to": "2026-12-02T00:00:00Z", "granularity": "hour"},
        {"from": "2025-10-01T00:00:00Z", "to": "2026-12-02T00:00:00Z", "granularity": "day"},
    ],
    ids=[
        "from not on the hour",
        "to not on the hour",
        "unsupported granularity",
        "missing granularity",
        "hourly range over 31 days",
        "daily range over 366 days",
    ],
)
async def test_timeseries_rejects_invalid_requests(
    client: httpx.AsyncClient, api_keys: dict[int, str], params: dict[str, str]
) -> None:
    response = await client.get(TIMESERIES_URL, params=params, headers=auth(api_keys[1]))

    assert response.status_code == 422

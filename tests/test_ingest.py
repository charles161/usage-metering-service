import asyncio
import random
from datetime import timedelta
from typing import Any

import asyncpg
import httpx
import pytest

from app.metrics import METRIC_IDS
from tests.factories import auth, event, hours_ago

EVENTS_URL = "/v1/events"
BATCH_URL = "/v1/events/batch"


async def _totals(admin: asyncpg.Pool, table: str, quantity: str, count: str) -> dict[str, int]:
    row = await admin.fetchrow(
        f"SELECT COALESCE(SUM({quantity}), 0)::bigint AS quantity,"
        f" COALESCE(SUM({count}), 0)::bigint AS events FROM {table}"
    )
    assert row is not None
    return dict(row)


async def _event_totals(admin: asyncpg.Pool) -> dict[str, int]:
    return await _totals(admin, "usage_events", "quantity", "1")


async def _delta_totals(admin: asyncpg.Pool) -> dict[str, int]:
    return await _totals(admin, "usage_hourly_deltas", "quantity_sum", "event_count")


# Authentication ---------------------------------------------------------------------------------


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": ""}, {"X-API-Key": "umk_demo_1_wrong"}])
async def test_missing_or_invalid_api_key_is_rejected(
    client: httpx.AsyncClient, admin: asyncpg.Pool, headers: dict[str, str]
) -> None:
    single = await client.post(EVENTS_URL, json=event(), headers=headers)
    batch = await client.post(BATCH_URL, json={"events": [event()]}, headers=headers)

    assert (single.status_code, batch.status_code) == (401, 401)
    assert await _event_totals(admin) == {"quantity": 0, "events": 0}


async def test_tenant_comes_from_the_api_key_never_from_the_payload(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    spoofed = await client.post(EVENTS_URL, json=event(tenant_id=2), headers=auth(api_keys[1]))
    honest = await client.post(
        EVENTS_URL, json=event(), headers=auth(api_keys[1]), params={"tenant_id": 2}
    )

    assert spoofed.status_code == 422
    assert honest.status_code == 200
    stored_for = await admin.fetch("SELECT DISTINCT tenant_id FROM usage_events")
    assert [row["tenant_id"] for row in stored_for] == [1]


# Recording --------------------------------------------------------------------------------------


async def test_single_event_is_stored_with_its_hourly_delta(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    occurred_at = hours_ago(3)
    payload = event(
        metric="tts_chars",
        quantity=42,
        occurred_at=occurred_at.isoformat(),
        metadata={"call": "c1"},
    )

    response = await client.post(EVENTS_URL, json=payload, headers=auth(api_keys[2]))

    assert response.status_code == 200
    assert response.json() == {"received": 1, "accepted": 1, "duplicates": 0}
    stored = await admin.fetchrow(
        "SELECT tenant_id, metric_id, quantity, event_id::text, occurred_at, metadata::text"
        " FROM usage_events"
    )
    assert stored is not None
    assert dict(stored) == {
        "tenant_id": 2,
        "metric_id": 4,
        "quantity": 42,
        "event_id": payload["event_id"],
        "occurred_at": occurred_at,
        "metadata": '{"call": "c1"}',
    }
    delta = await admin.fetchrow(
        "SELECT tenant_id, metric_id, bucket_hour, quantity_sum, event_count"
        " FROM usage_hourly_deltas"
    )
    assert delta is not None
    assert dict(delta) == {
        "tenant_id": 2,
        "metric_id": 4,
        "bucket_hour": occurred_at.replace(minute=0, second=0, microsecond=0),
        "quantity_sum": 42,
        "event_count": 1,
    }


async def test_batch_writes_one_delta_per_metric_and_hour(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    hour = hours_ago(5).replace(minute=0, second=0, microsecond=0)
    events = [
        event(metric="call_ms", quantity=10, occurred_at=(hour + timedelta(minutes=1)).isoformat()),
        event(
            metric="call_ms", quantity=20, occurred_at=(hour + timedelta(minutes=59)).isoformat()
        ),
        event(metric="stt_ms", quantity=5, occurred_at=(hour + timedelta(minutes=30)).isoformat()),
        event(metric="call_ms", quantity=7, occurred_at=(hour + timedelta(minutes=60)).isoformat()),
    ]

    response = await client.post(BATCH_URL, json={"events": events}, headers=auth(api_keys[1]))

    assert response.json() == {"received": 4, "accepted": 4, "duplicates": 0}
    deltas = await admin.fetch(
        "SELECT metric_id, bucket_hour, quantity_sum, event_count FROM usage_hourly_deltas"
        " ORDER BY bucket_hour, metric_id"
    )
    assert [tuple(delta) for delta in deltas] == [
        (1, hour, 30, 2),
        (2, hour, 5, 1),
        (1, hour + timedelta(hours=1), 7, 1),
    ]


async def test_late_event_from_ten_days_ago_lands_in_its_own_hour(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    occurred_at = hours_ago(24 * 10)

    response = await client.post(
        EVENTS_URL,
        json=event(quantity=9, occurred_at=occurred_at.isoformat()),
        headers=auth(api_keys[1]),
    )

    assert response.json()["accepted"] == 1
    assert await admin.fetchval("SELECT bucket_hour FROM usage_hourly_deltas") == (
        occurred_at.replace(minute=0, second=0, microsecond=0)
    )


# Idempotency ------------------------------------------------------------------------------------


async def test_resending_an_event_counts_it_once(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    payload = event(quantity=250)

    first = await client.post(EVENTS_URL, json=payload, headers=auth(api_keys[1]))
    second = await client.post(EVENTS_URL, json=payload, headers=auth(api_keys[1]))
    in_batch = await client.post(BATCH_URL, json={"events": [payload]}, headers=auth(api_keys[1]))

    assert first.json() == {"received": 1, "accepted": 1, "duplicates": 0}
    assert second.json() == {"received": 1, "accepted": 0, "duplicates": 1}
    assert in_batch.json() == {"received": 1, "accepted": 0, "duplicates": 1}
    assert await _event_totals(admin) == {"quantity": 250, "events": 1}
    assert await _delta_totals(admin) == {"quantity": 250, "events": 1}


async def test_duplicates_inside_one_batch_count_once(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    repeated = event(quantity=30)
    events = [repeated, event(quantity=1), repeated, repeated]

    response = await client.post(BATCH_URL, json={"events": events}, headers=auth(api_keys[1]))

    assert response.json() == {"received": 4, "accepted": 2, "duplicates": 2}
    assert await _event_totals(admin) == {"quantity": 31, "events": 2}
    assert await _delta_totals(admin) == {"quantity": 31, "events": 2}


async def test_fifty_concurrent_sends_of_one_event_count_once(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    payload = event(quantity=77)

    responses = await asyncio.gather(
        *(client.post(EVENTS_URL, json=payload, headers=auth(api_keys[1])) for _ in range(50))
    )

    assert {response.status_code for response in responses} == {200}
    assert sum(response.json()["accepted"] for response in responses) == 1
    assert await _event_totals(admin) == {"quantity": 77, "events": 1}
    assert await _delta_totals(admin) == {"quantity": 77, "events": 1}


async def test_concurrent_overlapping_batches_in_any_order_neither_deadlock_nor_double_count(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    events = [event(quantity=n + 1) for n in range(200)]
    shuffler = random.Random(7)

    def shuffled() -> dict[str, list[dict[str, Any]]]:
        return {"events": shuffler.sample(events, len(events))}

    responses = await asyncio.gather(
        *(client.post(BATCH_URL, json=shuffled(), headers=auth(api_keys[1])) for _ in range(24))
    )

    expected = {"quantity": sum(range(1, 201)), "events": 200}
    assert {response.status_code for response in responses} == {200}
    assert sum(response.json()["accepted"] for response in responses) == 200
    assert await _event_totals(admin) == expected
    assert await _delta_totals(admin) == expected


async def test_the_same_event_id_is_independent_across_tenants(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    payload = event(quantity=5)

    first = await client.post(EVENTS_URL, json=payload, headers=auth(api_keys[1]))
    second = await client.post(EVENTS_URL, json=payload, headers=auth(api_keys[2]))

    assert (first.json()["accepted"], second.json()["accepted"]) == (1, 1)
    rows = await admin.fetch("SELECT tenant_id FROM usage_events ORDER BY 1")
    assert [row["tenant_id"] for row in rows] == [1, 2]


# Validation -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"quantity": 0},
        {"quantity": -5},
        {"quantity": 1.5},
        {"metric": "gpu_seconds"},
        {"event_id": "not-a-uuid"},
        {"occurred_at": "2026-12-01T10:00:00"},
        {"occurred_at": hours_ago(24 * 91).isoformat()},
        {"occurred_at": hours_ago(-2).isoformat()},
    ],
    ids=[
        "zero quantity",
        "negative quantity",
        "fractional quantity",
        "unknown metric",
        "malformed event id",
        "timestamp without offset",
        "older than retention",
        "too far in the future",
    ],
)
async def test_invalid_event_is_rejected_and_nothing_is_stored(
    client: httpx.AsyncClient,
    admin: asyncpg.Pool,
    api_keys: dict[int, str],
    overrides: dict[str, Any],
) -> None:
    single = await client.post(EVENTS_URL, json=event(**overrides), headers=auth(api_keys[1]))
    batch = await client.post(
        BATCH_URL, json={"events": [event(), event(**overrides)]}, headers=auth(api_keys[1])
    )

    assert (single.status_code, batch.status_code) == (422, 422)
    assert batch.json()["detail"][0]["loc"][:3] == ["body", "events", 1]
    assert await _event_totals(admin) == {"quantity": 0, "events": 0}


@pytest.mark.parametrize("size", [0, 1001])
async def test_batch_must_hold_between_1_and_1000_events(
    client: httpx.AsyncClient, api_keys: dict[int, str], size: int
) -> None:
    response = await client.post(
        BATCH_URL, json={"events": [event() for _ in range(size)]}, headers=auth(api_keys[1])
    )

    assert response.status_code == 422


async def test_a_full_batch_of_1000_events_is_accepted(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    response = await client.post(
        BATCH_URL,
        json={"events": [event(quantity=2) for _ in range(1000)]},
        headers=auth(api_keys[1]),
    )

    assert response.json() == {"received": 1000, "accepted": 1000, "duplicates": 0}
    assert await _event_totals(admin) == {"quantity": 2000, "events": 1000}
    assert await _delta_totals(admin) == {"quantity": 2000, "events": 1000}


async def test_metric_ids_in_code_match_the_metrics_table(admin: asyncpg.Pool) -> None:
    rows = await admin.fetch("SELECT name, id FROM metrics")

    assert {row["name"]: row["id"] for row in rows} == {
        metric.value: metric_id for metric, metric_id in METRIC_IDS.items()
    }

import random
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest

from app.compactor import compact
from tests.factories import auth, event, hours_ago

SUMMARY_URL = "/v1/usage/summary"
HOUR = hours_ago(30).replace(minute=0, second=0, microsecond=0)


def _at(minutes: float) -> str:
    return (HOUR + timedelta(minutes=minutes)).isoformat()


async def _ingest(client: httpx.AsyncClient, api_key: str, events: list[dict[str, Any]]) -> None:
    response = await client.post("/v1/events/batch", json={"events": events}, headers=auth(api_key))
    assert response.status_code == 200, response.text


async def _summary(
    client: httpx.AsyncClient, api_key: str, start: datetime, end: datetime, **params: str
) -> dict[str, dict[str, int]]:
    response = await client.get(
        SUMMARY_URL,
        params={"from": start.isoformat(), "to": end.isoformat(), **params},
        headers=auth(api_key),
    )
    assert response.status_code == 200, response.text
    return {
        row["metric"]: {"total_quantity": row["total_quantity"], "event_count": row["event_count"]}
        for row in response.json()["metrics"]
    }


async def _raw_summary(
    admin: asyncpg.Pool, tenant_id: int, start: datetime, end: datetime
) -> dict[str, dict[str, int]]:
    rows = await admin.fetch(
        "SELECT m.name, COALESCE(SUM(e.quantity), 0)::bigint AS total_quantity,"
        " COUNT(e.id) AS event_count"
        " FROM metrics m LEFT JOIN usage_events e ON e.metric_id = m.id"
        " AND e.tenant_id = $1 AND e.occurred_at >= $2 AND e.occurred_at < $3"
        " GROUP BY m.name",
        tenant_id,
        start,
        end,
    )
    return {
        row["name"]: {"total_quantity": row["total_quantity"], "event_count": row["event_count"]}
        for row in rows
    }


async def test_summary_totals_each_metric_and_reports_units(
    client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    await _ingest(
        client,
        api_keys[1],
        [
            event(metric="call_ms", quantity=1000, occurred_at=_at(5)),
            event(metric="call_ms", quantity=500, occurred_at=_at(65)),
            event(metric="llm_tokens", quantity=42, occurred_at=_at(10)),
        ],
    )

    response = await client.get(
        SUMMARY_URL,
        params={"from": HOUR.isoformat(), "to": (HOUR + timedelta(hours=2)).isoformat()},
        headers=auth(api_keys[1]),
    )

    body = response.json()
    assert (body["from"], body["to"]) == (
        HOUR.isoformat().replace("+00:00", "Z"),
        (HOUR + timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
    )
    assert body["metrics"] == [
        {"metric": "call_ms", "unit": "milliseconds", "total_quantity": 1500, "event_count": 2},
        {"metric": "stt_ms", "unit": "milliseconds", "total_quantity": 0, "event_count": 0},
        {"metric": "llm_tokens", "unit": "tokens", "total_quantity": 42, "event_count": 1},
        {"metric": "tts_chars", "unit": "characters", "total_quantity": 0, "event_count": 0},
    ]


async def test_summary_is_identical_before_during_and_after_compaction(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    window = (HOUR, HOUR + timedelta(hours=3))
    await _ingest(client, api_keys[1], [event(quantity=10, occurred_at=_at(m)) for m in range(90)])
    only_deltas = await _summary(client, api_keys[1], *window)

    await compact(admin, batch_size=1000)
    only_rollup = await _summary(client, api_keys[1], *window)
    await _ingest(client, api_keys[1], [event(quantity=1, occurred_at=_at(m)) for m in range(90)])
    rollup_plus_deltas = await _summary(client, api_keys[1], *window)

    assert only_deltas["llm_tokens"] == {"total_quantity": 900, "event_count": 90}
    assert only_rollup == only_deltas
    assert rollup_plus_deltas["llm_tokens"] == {"total_quantity": 990, "event_count": 180}


async def test_summary_window_is_half_open(
    client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    start, end = HOUR + timedelta(minutes=10), HOUR + timedelta(minutes=140)
    await _ingest(
        client,
        api_keys[1],
        [
            event(quantity=1, occurred_at=(start - timedelta(microseconds=1)).isoformat()),
            event(quantity=10, occurred_at=start.isoformat()),
            event(quantity=100, occurred_at=(end - timedelta(microseconds=1)).isoformat()),
            event(quantity=1000, occurred_at=end.isoformat()),
        ],
    )

    summary = await _summary(client, api_keys[1], start, end)

    assert summary["llm_tokens"] == {"total_quantity": 110, "event_count": 2}


async def test_summary_is_exact_for_arbitrary_sub_hour_windows(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    rng = random.Random(20261208)
    span = timedelta(hours=72)

    def moment() -> datetime:
        return (
            HOUR - span + timedelta(microseconds=rng.randrange(span // timedelta(microseconds=1)))
        )

    def events(count: int) -> list[dict[str, Any]]:
        return [
            event(
                metric=rng.choice(["call_ms", "stt_ms", "llm_tokens", "tts_chars"]),
                quantity=rng.randint(1, 10_000),
                occurred_at=moment().isoformat(),
            )
            for _ in range(count)
        ]

    await _ingest(client, api_keys[1], events(400))
    await compact(admin, batch_size=1000)
    await _ingest(client, api_keys[1], events(400))
    await _ingest(client, api_keys[2], events(100))

    windows = [tuple(sorted((moment(), moment()))) for _ in range(40)]
    windows += [(start, start + timedelta(minutes=rng.randint(1, 50))) for start, _ in windows[:10]]
    windows += [(HOUR - timedelta(hours=40), end) for _, end in windows[:5]]
    windows += [(start, HOUR - timedelta(hours=1)) for start, _ in windows[:5]]

    for start, end in windows:
        assert await _summary(client, api_keys[1], start, end) == await _raw_summary(
            admin, 1, start, end
        ), f"drift for window {start} .. {end}"


async def test_summary_accepts_non_utc_offsets(
    client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    await _ingest(client, api_keys[1], [event(quantity=8, occurred_at=_at(45))])
    ist = "+05:30"
    start = (HOUR + timedelta(minutes=30)).astimezone(UTC) + timedelta(hours=5, minutes=30)
    end = start + timedelta(hours=1)

    response = await client.get(
        SUMMARY_URL,
        params={
            "from": start.replace(tzinfo=None).isoformat() + ist,
            "to": end.replace(tzinfo=None).isoformat() + ist,
            "metric": "llm_tokens",
        },
        headers=auth(api_keys[1]),
    )

    assert response.json()["metrics"] == [
        {"metric": "llm_tokens", "unit": "tokens", "total_quantity": 8, "event_count": 1}
    ]


async def test_summary_shows_each_tenant_only_its_own_usage(
    client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    window = (HOUR, HOUR + timedelta(hours=1))
    await _ingest(client, api_keys[1], [event(quantity=111, occurred_at=_at(1))])
    await _ingest(client, api_keys[2], [event(quantity=222, occurred_at=_at(1))])

    as_tenant_1 = await _summary(client, api_keys[1], *window, tenant_id="2")
    as_tenant_2 = await _summary(client, api_keys[2], *window)
    as_tenant_3 = await _summary(client, api_keys[3], *window)

    assert as_tenant_1["llm_tokens"]["total_quantity"] == 111
    assert as_tenant_2["llm_tokens"]["total_quantity"] == 222
    assert as_tenant_3["llm_tokens"]["total_quantity"] == 0


@pytest.mark.parametrize(
    "params",
    [
        {"from": "2026-12-01T00:00:00Z"},
        {"from": "2026-12-02T00:00:00Z", "to": "2026-12-01T00:00:00Z"},
        {"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T00:00:00Z"},
        {"from": "2026-12-01T00:00:00", "to": "2026-12-02T00:00:00"},
        {"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:00Z", "metric": "gpu_seconds"},
    ],
    ids=["missing to", "reversed", "empty", "no utc offset", "unknown metric"],
)
async def test_summary_rejects_invalid_windows(
    client: httpx.AsyncClient, api_keys: dict[int, str], params: dict[str, str]
) -> None:
    response = await client.get(SUMMARY_URL, params=params, headers=auth(api_keys[1]))

    assert response.status_code == 422


@pytest.mark.parametrize("path", ["/v1/usage/summary", "/v1/usage/timeseries", "/v1/usage/events"])
async def test_usage_endpoints_require_an_api_key(client: httpx.AsyncClient, path: str) -> None:
    params = {"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:00Z"}

    missing = await client.get(path, params=params)
    invalid = await client.get(path, params=params, headers=auth("umk_demo_1_wrong"))

    assert (missing.status_code, invalid.status_code) == (401, 401)

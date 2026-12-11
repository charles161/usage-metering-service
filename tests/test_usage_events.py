from datetime import datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest

from app.cursor import EventCursor
from tests.factories import auth, event, hours_ago

EVENTS_URL = "/v1/usage/events"
START = hours_ago(48).replace(minute=0, second=0, microsecond=0)
WINDOW = {"from": START.isoformat(), "to": (START + timedelta(hours=24)).isoformat()}


async def _ingest(client: httpx.AsyncClient, api_key: str, events: list[dict[str, Any]]) -> None:
    response = await client.post("/v1/events/batch", json={"events": events}, headers=auth(api_key))
    assert response.status_code == 200, response.text


async def _all_pages(
    client: httpx.AsyncClient, api_key: str, **params: Any
) -> list[list[dict[str, Any]]]:
    pages: list[list[dict[str, Any]]] = []
    cursor: str | None = None
    while True:
        query = WINDOW | params | ({"cursor": cursor} if cursor else {})
        response = await client.get(EVENTS_URL, params=query, headers=auth(api_key))
        assert response.status_code == 200, response.text
        body = response.json()
        pages.append(body["events"])
        cursor = body["next_cursor"]
        if cursor is None:
            return pages


def _spread_events(count: int) -> list[dict[str, Any]]:
    """Events a few seconds apart, with every third one sharing its neighbour's timestamp."""
    return [
        event(quantity=n + 1, occurred_at=(START + timedelta(seconds=7 * (n - n % 3))).isoformat())
        for n in range(count)
    ]


async def test_first_page_is_newest_first_with_full_event_details(
    client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    older = event(
        metric="call_ms", quantity=5, occurred_at=(START + timedelta(hours=1)).isoformat()
    )
    newer = event(
        metric="tts_chars",
        quantity=9,
        occurred_at=(START + timedelta(hours=2)).isoformat(),
        metadata={"voice": "nova", "retries": 2},
    )
    await _ingest(client, api_keys[1], [older, newer])

    response = await client.get(EVENTS_URL, params=WINDOW, headers=auth(api_keys[1]))

    assert response.json() == {
        "events": [
            {
                "event_id": newer["event_id"],
                "metric": "tts_chars",
                "quantity": 9,
                "occurred_at": newer["occurred_at"].replace("+00:00", "Z"),
                "metadata": {"voice": "nova", "retries": 2},
            },
            {
                "event_id": older["event_id"],
                "metric": "call_ms",
                "quantity": 5,
                "occurred_at": older["occurred_at"].replace("+00:00", "Z"),
                "metadata": None,
            },
        ],
        "next_cursor": None,
    }


async def test_paging_returns_every_event_exactly_once_in_order(
    client: httpx.AsyncClient, admin: asyncpg.Pool, api_keys: dict[int, str]
) -> None:
    await _ingest(client, api_keys[1], _spread_events(53))
    await _ingest(client, api_keys[2], _spread_events(10))
    expected = await admin.fetch(
        "SELECT event_id::text FROM usage_events WHERE tenant_id = 1"
        " ORDER BY occurred_at DESC, id DESC"
    )

    pages = await _all_pages(client, api_keys[1], limit=7)

    assert [len(page) for page in pages] == [7] * 7 + [4]
    seen = [row["event_id"] for page in pages for row in page]
    assert seen == [row["event_id"] for row in expected]


async def test_last_page_that_exactly_fills_the_limit_has_no_next_cursor(
    client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    await _ingest(client, api_keys[1], _spread_events(20))

    pages = await _all_pages(client, api_keys[1], limit=10)

    assert [len(page) for page in pages] == [10, 10]


async def test_events_arriving_mid_pagination_cause_no_duplicates_or_gaps(
    client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    original = _spread_events(30)
    await _ingest(client, api_keys[1], original)
    first = (
        await client.get(EVENTS_URL, params=WINDOW | {"limit": 10}, headers=auth(api_keys[1]))
    ).json()

    newest = (START + timedelta(hours=23)).isoformat()
    await _ingest(client, api_keys[1], [event(occurred_at=newest) for _ in range(15)])
    rest = await _all_pages(client, api_keys[1], limit=10, cursor=first["next_cursor"])

    seen = [row["event_id"] for page in [first["events"], *rest] for row in page]
    assert sorted(seen) == sorted(item["event_id"] for item in original)
    assert len(seen) == len(set(seen))


async def test_events_respect_window_and_metric_filter(
    client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    def at(moment: datetime, metric: str) -> dict[str, Any]:
        return event(metric=metric, occurred_at=moment.isoformat())

    end = START + timedelta(hours=24)
    inside = [at(START, "call_ms"), at(end - timedelta(microseconds=1), "call_ms")]
    outside = [
        at(START - timedelta(microseconds=1), "call_ms"),
        at(end, "call_ms"),
        at(START + timedelta(hours=1), "stt_ms"),
    ]
    await _ingest(client, api_keys[1], inside + outside)

    pages = await _all_pages(client, api_keys[1], metric="call_ms", limit=1)

    seen = {row["event_id"] for page in pages for row in page}
    assert seen == {item["event_id"] for item in inside}


async def test_a_cursor_cannot_reach_outside_the_window_or_into_another_tenant(
    client: httpx.AsyncClient, api_keys: dict[int, str]
) -> None:
    after_window = START + timedelta(hours=30)
    await _ingest(client, api_keys[1], [event(occurred_at=after_window.isoformat())])
    await _ingest(
        client, api_keys[2], [event(occurred_at=(START + timedelta(hours=1)).isoformat())]
    )
    cursor = EventCursor(occurred_at=after_window + timedelta(hours=1), id=2**62).encode()

    as_tenant_1 = await client.get(
        EVENTS_URL, params=WINDOW | {"cursor": cursor}, headers=auth(api_keys[1])
    )
    as_tenant_3 = await client.get(
        EVENTS_URL, params=WINDOW | {"cursor": cursor}, headers=auth(api_keys[3])
    )

    assert as_tenant_1.json() == {"events": [], "next_cursor": None}
    assert as_tenant_3.json() == {"events": [], "next_cursor": None}


@pytest.mark.parametrize(
    "params",
    [{"cursor": "not-a-cursor"}, {"cursor": "bm9wZQ"}, {"limit": 0}, {"limit": 501}],
    ids=[
        "garbage cursor",
        "well-formed base64 but not a cursor",
        "limit too small",
        "limit too big",
    ],
)
async def test_events_rejects_invalid_paging_parameters(
    client: httpx.AsyncClient, api_keys: dict[int, str], params: dict[str, Any]
) -> None:
    response = await client.get(EVENTS_URL, params=WINDOW | params, headers=auth(api_keys[1]))

    assert response.status_code == 422


def test_cursor_round_trips_with_microsecond_precision() -> None:
    cursor = EventCursor(occurred_at=START + timedelta(microseconds=123457), id=9_000_000_000_123)

    assert EventCursor.decode(cursor.encode()) == cursor

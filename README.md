# Usage metering service

Multi-tenant usage metering backend: FastAPI + asyncpg + PostgreSQL 16. Two containers, no
Redis, no Kafka. Every number in this README was measured on this machine against the live
50,000,000-row database; the raw report is [`benchmarks/results.md`](benchmarks/results.md).

| | Measured |
|---|--:|
| Rows in `usage_events` after seeding | 50,000,000 (16 weekly partitions, 1,000 tenants) |
| 30-day summary for the largest tenant (4.3M events), one client | 3.88 ms p50, 8.71 ms p99 |
| Raw event page by keyset cursor, one client | 3.01 ms p50, 5.39 ms p99 |
| Batch ingest, 16 writers x 200 events | 77,608 events/s, 0 errors |
| 10,000 events/s + 200 reads/s together | reads 6-15 ms p50, 0 errors |
| Events double counted across 2,568,200 writes with 134,400 retries | 0 |

## Run it

```bash
make up          # docker compose up --build -d --wait  → postgres + api
make keys        # print demo API keys
make test        # 101 integration tests against real PostgreSQL
make lint        # ruff + mypy --strict
make seed-50m    # 50,000,000 events, 1,000 tenants (163 s here; needs ~15 GB of disk)
make benchmark   # writes benchmarks/results.md and results.json (a few minutes)
```

`docker compose up --build` works on its own; `make up` only adds `-d --wait`. The API listens on
`127.0.0.1:8000`, PostgreSQL on `127.0.0.1:5432`. Copy `.env.example` to `.env` to change ports,
bind address, passwords or the worker count. The seeder refuses to run on a database that already
holds events; `docker compose down -v` resets it.

Demo keys are deterministic, so these work on any fresh stack:

| Tenant | Tier | Seeded events | API key |
|---|---|--:|---|
| `tenant_1` | enterprise (largest) | 4,309,402 | `umk_demo_1_5e58dd6529f7bb3605c6db6c` |
| `tenant_500` | starter | about 12,000 | `umk_demo_500_7a0f88727e681915317d3ec4` |

```bash
KEY=umk_demo_500_7a0f88727e681915317d3ec4

curl -s -H "X-API-Key: $KEY" \
  "localhost:8000/v1/usage/summary?from=2026-11-11T00:00:00Z&to=2026-12-11T00:00:00Z"

curl -s -H "X-API-Key: $KEY" \
  "localhost:8000/v1/usage/timeseries?from=2026-12-10T00:00:00Z&to=2026-12-11T00:00:00Z&granularity=day&metric=llm_tokens"

curl -s -H "X-API-Key: $KEY" \
  "localhost:8000/v1/usage/events?from=2026-11-11T00:00:00Z&to=2026-12-11T00:00:00Z&limit=2"

curl -s -X POST localhost:8000/v1/events -H "X-API-Key: $KEY" -H 'content-type: application/json' \
  -d "{\"event_id\":\"$(uuidgen)\",\"metric\":\"llm_tokens\",\"quantity\":1200,\"occurred_at\":\"$(date -u +%FT%TZ)\"}"
```

## API

All `/v1` routes need `X-API-Key`. The tenant always comes from the key, never from the payload.

| Route | Behaviour |
|---|---|
| `POST /v1/events` | One event: `event_id` (UUID), `metric`, `quantity` (> 0), `occurred_at` (with offset), optional `metadata`. Returns `{received, accepted, duplicates}`. |
| `POST /v1/events/batch` | `{"events": [...]}`, 1 to 1,000 events, one atomic statement. `422` if any event is older than 90 days or more than 1 hour in the future; nothing is stored. |
| `GET /v1/usage/summary?from&to[&metric]` | Exact totals per metric for `[from, to)`, any sub-hour boundaries. |
| `GET /v1/usage/timeseries?from&to&granularity=hour\|day[&metric]` | Buckets in UTC. `from`/`to` must be hour-aligned; up to 31 days hourly, 366 days daily. |
| `GET /v1/usage/events?from&to[&metric][&limit][&cursor]` | Raw events, newest first, keyset paging with an opaque cursor (no `OFFSET`), `limit` up to 500. |
| `GET /health` | Database reachability, pool sizes, pending deltas and the age of the oldest one. |

Metrics: `call_ms`, `stt_ms`, `llm_tokens`, `tts_chars`.

## How it works

```
POST /v1/events[/batch] ──► one statement ──► usage_events          (weekly partitions, source of truth)
                                         └──► usage_hourly_deltas   (append-only, one row per metric+hour per request)
                                                    │  compactor, every 2 s, one statement:
                                                    ▼  DELETE … RETURNING → upsert
                                              usage_hourly           (tenant, hour, metric) → sum, count

summary / timeseries ──► usage_hourly + usage_hourly_deltas  (+ raw events for the two partial edge hours)
drill-down           ──► usage_events by (tenant_id, occurred_at DESC, id DESC)
```

**Idempotency.** `UNIQUE (tenant_id, event_id, occurred_at)` plus `ON CONFLICT DO NOTHING`. The
delta row is built from the `RETURNING` set of the insert, inside the same statement, so only
events that were actually stored are counted, and a batch is all or nothing. Rows are inserted in
`(event_id, occurred_at)` order so overlapping concurrent batches lock in the same order and
cannot deadlock.

**Why an append-only delta table.** Upserting `usage_hourly` from the request path would make
every writer of a busy tenant queue on the same row lock for the current hour. Appending a delta
never contends. One background task folds deltas into the rollup.

**Why totals are never wrong mid-compaction.** The compactor moves deltas with a single
statement (`DELETE … RETURNING` feeding the upsert), and a read sums rollup and deltas in a single
statement. Under MVCC each statement sees one snapshot, so a delta is visible either in the delta
table or in the rollup, never both and never neither. `tests/test_consistency.py:60` races
writers, two compactors and six readers and checks every read.

**Tenant isolation.** Request handlers connect as `app_user` (not superuser, `NOBYPASSRLS`).
Every request runs in a transaction that starts with
`SELECT set_config('app.current_tenant_id', $1, true)`. All three usage tables have row-level
security enabled and forced; with no tenant set the policy matches nothing. Queries also carry an
explicit `tenant_id = $1` so the planner can use the index; RLS is the backstop, and
`tests/test_rls.py:37` proves it by selecting with no `WHERE` at all.

**Partitions.** `usage_events` is range-partitioned by week on `occurred_at`.
`ensure_usage_partitions(start, end)` runs at startup and hourly, covering retention plus 14 days
ahead.

## Decisions and trade-offs

| Decision | Why | Cost |
|---|---|---|
| Rollup primary key `INCLUDE (quantity_sum, event_count)` | Turns rollup reads into index-only scans so queries avoid scattered heap page fetches (e.g., 10 buffers with `Heap Fetches: 0` for 300 vacuumed rollup rows in `benchmarks/results.md`). | Index is as large as the heap (rollup is 1.01 GiB for 6.8M rows). |
| Exact sub-hour summaries: rollup for whole hours, raw events for the two partial hours | Billing numbers must be exact for any window. | Cost grows with the events in those two hours. 1.35M edge events took 1.32 s. See "What breaks first". |
| Idempotency key includes `occurred_at` | PostgreSQL requires the partition key in every unique index on a partitioned table. | The same `event_id` resent with a different `occurred_at` counts twice. Clients must retry with identical payloads. |
| First write wins | A retry with the same key and a different quantity is reported as a duplicate, not an error. | Payload mismatches are silent. |
| `authenticate_api_key()` is `SECURITY DEFINER` | `app_user` has no `SELECT` on `tenants`, so a SQL injection in a handler still cannot list key hashes. | One function to audit. |
| API key cache: 60 s TTL, LRU, 10,000 entries per worker | No database round trip for auth on the hot path. | A revoked key keeps working for up to 60 s. |
| Transaction-level advisory lock for the compactor | Released automatically on commit or crash, and it works behind a transaction-mode pooler. A session lock would not. | Lock is retaken per batch. |
| No foreign keys on `usage_events` | An FK check per inserted row for values the API already controls. | Integrity is enforced by the API, not the schema. |
| Pool reset hook is a no-op | asyncpg ran `RESET ALL` on every release: one extra round trip per request. The tenant setting is transaction-local, so there is nothing to reset. `tests/test_rls.py:73` covers the abandoned-transaction case. | Any future session-level `SET` would leak; none exist. |
| `date_bin` instead of `date_trunc(…, 'UTC')` | Avoids per-row timezone name resolution when aggregating thousands of hourly rollup rows into daily buckets. | Daily buckets are UTC days only. |
| Migration runner in the API container | Tests, compose and the seeder apply the same `sql/` files the same way. | API startup takes an advisory lock for a few milliseconds. |
| Seeder generates rows inside PostgreSQL, six partitions in parallel, indexes built after load, then `ATTACH PARTITION` | 50M rows in 163 s (306,302 rows/s). Through the batch API at the measured ingest rate it would take over 10 minutes. | Seeded data skips the API path. `tests/test_seed.py:85` checks the API serves it and keeps ingesting on top. |

## Measured results

Machine: 8 vCPUs (Intel Xeon E5-2697A v4, 2.6 GHz, VMware guest), 31 GiB RAM, shared with
other workloads. The load generator, the API (4 workers) and PostgreSQL all run on it.
PostgreSQL 16.16, `shared_buffers=4GB`. Run timestamp: `2026-12-11T18:06:03+00:00`.

### Dataset

| | |
|---|--:|
| `usage_events` rows (`SELECT count(*)`) | 50,000,000 |
| Event time range | 2026-09-12 17:00 to 2026-12-11 16:59 UTC |
| Weekly partitions | 16 |
| `usage_events` heap | 3.57 GiB |
| `usage_events` indexes | 4.20 GiB |
| ├ `(tenant_id, occurred_at DESC, id DESC)` | 1.89 GiB |
| └ `(tenant_id, event_id, occurred_at)` unique | 2.31 GiB |
| `usage_hourly` (6,805,302 rows) | 1.01 GiB |
| Whole database | 8.79 GiB |
| Seed time | 163.2 s |

| Tier | Tenants | Events | Share |
|---|--:|--:|--:|
| enterprise | 10 | 20,007,949 | 40.0% |
| growth | 90 | 17,495,950 | 35.0% |
| starter | 900 | 12,496,101 | 25.0% |

### Reads, one client, no other load

All for the largest tenant, 300 sequential requests each, measured at the HTTP client.

| Request | p50 ms | p95 ms | p99 ms |
|---|--:|--:|--:|
| Summary, 30 days | 3.88 | 5.69 | 8.71 |
| Summary, sub-hour edges (historical windows) | 6.56 | 74.01 | 260.47 |
| Timeseries, 90 days daily | 10.52 | 16.23 | 28.23 |
| Events, first page of 50 | 3.21 | 4.69 | 5.90 |
| Events, pages 2 to 301 by cursor | 3.01 | 4.69 | 5.39 |

The 90-day timeseries is the one steady read over 10 ms: 6.8 ms in the database for 8,620
rollup rows, plus the HTTP round trip. A daily rollup tier would cut it to 360 rows.

### Writes only

16 writers, batches of 200, each sending as soon as the last batch is acknowledged, 20 s.

| | |
|---|--:|
| Events accepted | 1,554,600 |
| Throughput | **77,608 events/s** (408.5 requests/s) |
| Errors | 0 |
| `POST /v1/events/batch` p50 / p95 / p99 | 32.23 / 63.68 / 89.58 ms |
| WAL | 563 bytes per event |
| Compaction backlog at worst | 52,042 deltas, oldest 17.13 s |

### Reads and writes together

Half of all batches go to the largest tenant. 5% of batches are sent twice. 2% of events are up
to 10 days late. Read mix: 35% 30-day summary, 10% sub-hour summary, 20% 90-day timeseries, 35%
event pages.

**Fixed arrival rate: 50 batches/s (10,000 events/s) + 200 reads/s, 30 s.** Requests are sent on
a schedule regardless of replies, and latency counts from the scheduled send time, so slow
replies cannot hide queueing. This is the run to read for latency.

| Request | Requests | p50 ms | p95 ms | p99 ms |
|---|--:|--:|--:|--:|
| Events page | 2,096 | 6.43 | 14.89 | 23.39 |
| Summary, 30 days | 2,060 | 7.61 | 16.17 | 24.23 |
| Summary, sub-hour edges | 622 | 13.34 | 42.59 | 73.69 |
| Timeseries, 90 days daily | 1,222 | 15.42 | 28.19 | 40.58 |
| `POST /v1/events/batch` (200 events) | 1,573 | 16.90 | 47.27 | 95.85 |

9,964 events/s accepted, 0 errors, backlog at worst 567 deltas (1.37 s old).

**Saturation: 16 writers + 32 readers, each sending as fast as replies come back, 30 s.** All
eight cores are saturated, so these latencies are mostly queueing behind CPU and compaction
backlog. This run shows the single-node ceiling and confirms zero errors under saturation.

| Request | Requests | p50 ms | p95 ms | p99 ms |
|---|--:|--:|--:|--:|
| Events page | 1,594 | 65.82 | 146.08 | 305.82 |
| Summary, 30 days | 1,583 | 244.87 | 684.88 | 1413.20 |
| Summary, sub-hour edges | 429 | 141.89 | 488.52 | 1066.52 |
| Timeseries, 90 days daily | 885 | 277.27 | 694.76 | 970.22 |
| `POST /v1/events/batch` (200 events) | 3,758 | 101.90 | 249.93 | 623.35 |

23,676 events/s and 149 reads/s at once, 0 errors, backlog at worst 74,383 deltas (43.07 s old).

### Integrity after all three runs

| | |
|---|--:|
| Rows added to `usage_events` | 2,568,200 |
| Distinct events sent | 2,568,200 |
| Events the API reported as accepted | 2,568,200 |
| Retried duplicates rejected | 134,400 |
| Request errors | 0 |
| `SUM(quantity)` over raw events | 4640333032409 |
| `SUM(quantity_sum)` over rollup + deltas | 4640333032409 |

The benchmark exits non-zero if any request fails or either equality does not hold.

### What the numbers do not cover

- **Warm cache.** Before measuring, `pg_prewarm` loads the rollup and the three newest partitions
  (2.63 GiB). Cold-cache latency depends on random disk IOPS while pages load into `shared_buffers`.
- **Live-hour sub-hour windows for a very large tenant.** After the load, the largest tenant had
  1,348,949 events inside the two partial hours of a window ending now. That summary took
  **1,315.52 ms p50**. The mixed runs use historical sub-hour windows; this case is reported
  separately because it is the first thing that breaks.
- **One machine.** No network between client and server, and the client competes for CPU.

## Query plans

`EXPLAIN (ANALYZE, BUFFERS)` of the statements the API runs, as `app_user` with row-level
security active, on the 50M-row database. Verbatim; all six plans are in
[`benchmarks/results.md`](benchmarks/results.md).

### 30-day summary: rollup only, 1.8 ms

Index-only scan of 2,880 rollup rows. The two raw-event branches are removed at plan time
(`One-Time Filter: false`) because the window has no partial hours. The
`current_setting('app.current_tenant_id')` filter is the RLS policy. `Heap Fetches: 964` are
the hours the benchmark had just written before autovacuum refreshed the visibility map.

```
GroupAggregate  (cost=110.85..111.06 rows=4 width=38) (actual time=1.708..1.726 rows=4 loops=1)
  Group Key: m.id
  Buffers: shared hit=948
  ->  Merge Left Join  (cost=110.85..110.95 rows=4 width=86) (actual time=1.699..1.704 rows=4 loops=1)
        Merge Cond: (m.id = u.metric_id)
        Buffers: shared hit=948
        ->  Sort  (cost=1.08..1.09 rows=4 width=22) (actual time=0.015..0.016 rows=4 loops=1)
              Sort Key: m.id
              Sort Method: quicksort  Memory: 25kB
              Buffers: shared hit=1
              ->  Seq Scan on metrics m  (cost=0.00..1.04 rows=4 width=22) (actual time=0.008..0.009 rows=4 loops=1)
                    Buffers: shared hit=1
        ->  Sort  (cost=109.77..109.79 rows=7 width=66) (actual time=1.680..1.682 rows=4 loops=1)
              Sort Key: u.metric_id
              Sort Method: quicksort  Memory: 25kB
              Buffers: shared hit=947
              ->  Subquery Scan on u  (cost=109.43..109.68 rows=7 width=66) (actual time=1.667..1.679 rows=4 loops=1)
                    Buffers: shared hit=947
                    ->  Append  (cost=109.43..109.61 rows=7 width=66) (actual time=1.666..1.677 rows=4 loops=1)
                          Buffers: shared hit=947
                          ->  HashAggregate  (cost=109.43..109.49 rows=4 width=66) (actual time=1.666..1.667 rows=4 loops=1)
                                Group Key: usage_hourly.metric_id
                                Batches: 1  Memory Usage: 24kB
                                Buffers: shared hit=947
                                ->  Result  (cost=0.56..92.93 rows=2199 width=18) (actual time=0.022..1.178 rows=2880 loops=1)
                                      One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                      Buffers: shared hit=947
                                      ->  Index Only Scan using usage_hourly_pkey on usage_hourly  (cost=0.56..92.93 rows=2199 width=18) (actual time=0.018..0.937 rows=2880 loops=1)
                                            Index Cond: ((tenant_id = 1) AND (bucket_hour >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (bucket_hour < '2026-12-11 19:00:00+00'::timestamp with time zone))
                                            Heap Fetches: 964
                                            Buffers: shared hit=947
                          ->  HashAggregate  (cost=0.02..0.04 rows=1 width=66) (actual time=0.006..0.006 rows=0 loops=1)
                                Group Key: usage_hourly_deltas.metric_id
                                Batches: 1  Memory Usage: 24kB
                                ->  Result  (cost=0.01..0.01 rows=1 width=18) (actual time=0.005..0.005 rows=0 loops=1)
                                      One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                      ->  Seq Scan on usage_hourly_deltas  (cost=0.01..0.01 rows=1 width=18) (actual time=0.003..0.003 rows=0 loops=1)
                                            Filter: ((bucket_hour >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (bucket_hour < '2026-12-11 19:00:00+00'::timestamp with time zone) AND (tenant_id = 1))
                          ->  Subquery Scan on "*SELECT* 3"  (cost=0.00..0.03 rows=1 width=66) (actual time=0.001..0.001 rows=0 loops=1)
                                ->  HashAggregate  (cost=0.00..0.01 rows=1 width=42) (actual time=0.001..0.001 rows=0 loops=1)
                                      Group Key: metric_id
                                      Batches: 1  Memory Usage: 24kB
                                      ->  Result  (cost=0.00..0.00 rows=0 width=0) (actual time=0.000..0.000 rows=0 loops=1)
                                            One-Time Filter: false
                          ->  Subquery Scan on "*SELECT* 4"  (cost=0.00..0.03 rows=1 width=66) (actual time=0.001..0.001 rows=0 loops=1)
                                ->  HashAggregate  (cost=0.00..0.01 rows=1 width=42) (actual time=0.000..0.001 rows=0 loops=1)
                                      Group Key: metric_id
                                      Batches: 1  Memory Usage: 24kB
                                      ->  Result  (cost=0.00..0.00 rows=0 width=0) (actual time=0.000..0.000 rows=0 loops=1)
                                            One-Time Filter: false
Planning Time: 0.458 ms
Execution Time: 1.826 ms
```

### Raw event drill-down: partition pruning, 0.11 ms

The 30-day window prunes 16 partitions to 5 at plan time. The newest one fills the page; the
other four are `never executed`. The cursor is the `ROW(occurred_at, id) < ROW(…)` index
condition, so page 300 costs the same as page 1.

```
Limit  (cost=2.15..7.92 rows=51 width=74) (actual time=0.021..0.060 rows=51 loops=1)
  Buffers: shared hit=54
  ->  Append  (cost=2.15..314798.59 rows=2784107 width=74) (actual time=0.020..0.056 rows=51 loops=1)
        Buffers: shared hit=54
        ->  Result  (cost=0.43..103498.91 rows=1562341 width=74) (actual time=0.020..0.052 rows=51 loops=1)
              One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
              Buffers: shared hit=54
              ->  Index Scan using usage_events_2026w50_tenant_id_occurred_at_id_idx on usage_events_2026w50 usage_events_5  (cost=0.43..103498.91 rows=1562341 width=74) (actual time=0.017..0.044 rows=51 loops=1)
                    Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at <= '2026-12-11 19:00:00+00'::timestamp with time zone) AND (ROW(occurred_at, id) < ROW('2026-12-11 19:00:00+00'::timestamp with time zone, '0'::bigint)))
                    Buffers: shared hit=54
        ->  Result  (cost=0.43..50546.74 rows=337469 width=74) (never executed)
              One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
              ->  Index Scan using usage_events_2026w49_tenant_id_occurred_at_id_idx on usage_events_2026w49 usage_events_4  (cost=0.43..50546.74 rows=337469 width=74) (never executed)
                    Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at <= '2026-12-11 19:00:00+00'::timestamp with time zone) AND (ROW(occurred_at, id) < ROW('2026-12-11 19:00:00+00'::timestamp with time zone, '0'::bigint)))
        ->  Result  (cost=0.43..50464.21 rows=344711 width=74) (never executed)
              One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
              ->  Index Scan using usage_events_2026w48_tenant_id_occurred_at_id_idx on usage_events_2026w48 usage_events_3  (cost=0.43..50464.21 rows=344711 width=74) (never executed)
                    Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at <= '2026-12-11 19:00:00+00'::timestamp with time zone) AND (ROW(occurred_at, id) < ROW('2026-12-11 19:00:00+00'::timestamp with time zone, '0'::bigint)))
        ->  Result  (cost=0.43..50110.48 rows=333180 width=74) (never executed)
              One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
              ->  Index Scan using usage_events_2026w47_tenant_id_occurred_at_id_idx on usage_events_2026w47 usage_events_2  (cost=0.43..50110.48 rows=333180 width=74) (never executed)
                    Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at <= '2026-12-11 19:00:00+00'::timestamp with time zone) AND (ROW(occurred_at, id) < ROW('2026-12-11 19:00:00+00'::timestamp with time zone, '0'::bigint)))
        ->  Result  (cost=0.43..46257.71 rows=206406 width=74) (never executed)
              One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
              ->  Index Scan using usage_events_2026w46_tenant_id_occurred_at_id_idx on usage_events_2026w46 usage_events_1  (cost=0.43..46257.71 rows=206406 width=74) (never executed)
                    Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at <= '2026-12-11 19:00:00+00'::timestamp with time zone) AND (ROW(occurred_at, id) < ROW('2026-12-11 19:00:00+00'::timestamp with time zone, '0'::bigint)))
Planning Time: 0.340 ms
Execution Time: 0.108 ms
```

### 90-day daily timeseries: 6.8 ms

```
Sort  (cost=567.10..568.75 rows=661 width=26) (actual time=6.740..6.757 rows=360 loops=1)
  Sort Key: (date_bin('1 day'::interval, "*SELECT* 1".bucket_hour, '2000-01-01 00:00:00+00'::timestamp with time zone)), "*SELECT* 1".metric_id
  Sort Method: quicksort  Memory: 44kB
  Buffers: shared hit=1020
  ->  HashAggregate  (cost=521.27..536.14 rows=661 width=26) (actual time=6.493..6.646 rows=360 loops=1)
        Group Key: date_bin('1 day'::interval, "*SELECT* 1".bucket_hour, '2000-01-01 00:00:00+00'::timestamp with time zone), "*SELECT* 1".metric_id
        Batches: 1  Memory Usage: 169kB
        Buffers: shared hit=1020
        ->  Result  (cost=0.56..455.20 rows=6607 width=26) (actual time=0.024..4.874 rows=8620 loops=1)
              Buffers: shared hit=1020
              ->  Append  (cost=0.56..372.61 rows=6607 width=26) (actual time=0.024..3.882 rows=8620 loops=1)
                    Buffers: shared hit=1020
                    ->  Subquery Scan on "*SELECT* 1"  (cost=0.56..339.55 rows=6606 width=26) (actual time=0.023..3.353 rows=8620 loops=1)
                          Buffers: shared hit=1020
                          ->  Result  (cost=0.56..273.49 rows=6606 width=26) (actual time=0.023..2.616 rows=8620 loops=1)
                                One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                Buffers: shared hit=1020
                                ->  Index Only Scan using usage_hourly_pkey on usage_hourly  (cost=0.56..273.49 rows=6606 width=26) (actual time=0.020..1.894 rows=8620 loops=1)
                                      Index Cond: ((tenant_id = 1) AND (bucket_hour >= '2026-09-13 00:00:00+00'::timestamp with time zone) AND (bucket_hour < '2026-12-12 00:00:00+00'::timestamp with time zone))
                                      Heap Fetches: 964
                                      Buffers: shared hit=1020
                    ->  Subquery Scan on "*SELECT* 2"  (cost=0.01..0.02 rows=1 width=26) (actual time=0.008..0.008 rows=0 loops=1)
                          ->  Result  (cost=0.01..0.01 rows=1 width=26) (actual time=0.008..0.008 rows=0 loops=1)
                                One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                ->  Seq Scan on usage_hourly_deltas  (cost=0.01..0.01 rows=1 width=26) (actual time=0.005..0.005 rows=0 loops=1)
                                      Filter: ((bucket_hour >= '2026-09-13 00:00:00+00'::timestamp with time zone) AND (bucket_hour < '2026-12-12 00:00:00+00'::timestamp with time zone) AND (tenant_id = 1))
Planning Time: 0.203 ms
Execution Time: 6.818 ms
```

### The same 30-day summary from raw events: 934 ms

What the rollup avoids: 201,009 buffers against 948, and **512 times slower**. Three of the five
partition branches are cut at the marked line; they have the same shape as the first.
Everything else is verbatim.

```
Finalize GroupAggregate  (cost=280343.24..280344.31 rows=4 width=18) (actual time=835.438..932.213 rows=4 loops=1)
  Group Key: usage_events.metric_id
  Buffers: shared hit=201009
  ->  Gather Merge  (cost=280343.24..280344.17 rows=8 width=42) (actual time=835.408..932.179 rows=12 loops=1)
        Workers Planned: 2
        Workers Launched: 2
        Buffers: shared hit=201009
        ->  Sort  (cost=279343.21..279343.22 rows=4 width=42) (actual time=809.008..809.014 rows=4 loops=3)
              Sort Key: usage_events.metric_id
              Sort Method: quicksort  Memory: 25kB
              Buffers: shared hit=201009
              Worker 0:  Sort Method: quicksort  Memory: 25kB
              Worker 1:  Sort Method: quicksort  Memory: 25kB
              ->  Partial HashAggregate  (cost=279343.12..279343.17 rows=4 width=42) (actual time=808.973..808.979 rows=4 loops=3)
                    Group Key: usage_events.metric_id
                    Batches: 1  Memory Usage: 24kB
                    Buffers: shared hit=200995
                    Worker 0:  Batches: 1  Memory Usage: 24kB
                    Worker 1:  Batches: 1  Memory Usage: 24kB
                    ->  Parallel Append  (cost=6128.51..270641.92 rows=1160160 width=10) (actual time=60.555..673.838 rows=936132 loops=3)
                          Buffers: shared hit=200995
                          ->  Result  (cost=6273.64..45132.41 rows=143644 width=10) (actual time=78.143..380.949 rows=335246 loops=1)
                                One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                Buffers: shared hit=37998
                                ->  Parallel Bitmap Heap Scan on usage_events_2026w48 usage_events_3  (cost=6273.64..45132.41 rows=143644 width=10) (actual time=59.827..335.277 rows=335246 loops=1)
                                      Recheck Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 19:00:00+00'::timestamp with time zone))
                                      Buffers: shared hit=37998
                                      ->  Bitmap Index Scan on usage_events_2026w48_tenant_id_occurred_at_id_idx  (cost=0.00..6187.44 rows=344745 width=0) (actual time=53.546..53.547 rows=335246 loops=1)
                                            Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 19:00:00+00'::timestamp with time zone))
                                            Buffers: shared hit=1655
                          [... three more Parallel Bitmap Heap Scan branches: usage_events_2026w49, w47, w46 ...]
                          ->  Result  (cost=0.01..88044.78 rows=651040 width=10) (actual time=6.019..237.639 rows=528879 loops=3)
                                One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                Buffers: shared hit=49477
                                ->  Parallel Seq Scan on usage_events_2026w50 usage_events_5  (cost=0.01..88044.78 rows=651040 width=10) (actual time=0.026..186.205 rows=528879 loops=3)
                                      Filter: ((occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 19:00:00+00'::timestamp with time zone) AND (tenant_id = 1))
                                      Rows Removed by Filter: 1234212
                                      Buffers: shared hit=49477
Planning Time: 0.397 ms
JIT:
  Functions: 105
  Options: Inlining false, Optimization false, Expressions true, Deforming true
  Timing: Generation 6.389 ms, Inlining 0.000 ms, Optimization 2.139 ms, Emission 52.519 ms, Total 61.047 ms
Execution Time: 934.255 ms
```

## What breaks first at 10x

500M rows and 10x traffic, in the order the measurements say things fail.

**1. Live-hour exact summaries for whales (already slow at 1x under burst).** 1.35M edge events
cost 1.32 s; 10x is over 13 s. Fix inside PostgreSQL: a per-minute rollup tier for the last few
hours, so the raw scan is bounded to two partial minutes. This comes before any infrastructure.

**2. CPU and connections on the single node.** The ceiling here is 77.6K events/s write-only, or
23.7K events/s with 149 reads/s at saturation. Ten times the fixed-rate run is 100K events/s plus
2,000 reads/s: past both.
- First: **PgBouncer and read replicas.** Ten times the API workers at 10 connections each is 400
  connections against `max_connections=200`. The service is already compatible with transaction
  pooling: tenant context is transaction-local and the compactor lock is transaction-level.
  Summary and timeseries move to replicas and stay internally consistent, because rollup and
  deltas replicate together; they are only as fresh as replica lag.
- Then: **asynchronous ingestion.** The API validates, appends to a durable queue and returns
  `202`; a few workers `COPY` large batches into the partitions and write one delta row per
  (tenant, hour, metric) per batch. That removes per-request transaction and index-probe overhead
  and lets ingestion ride out a database failover. Cost: `accepted`/`duplicates` counts are no
  longer in the response, and read-your-writes becomes eventual.

**3. Memory against the hot set.** The hot set is 2.63 GiB today and fits in 4 GiB of
`shared_buffers`. At 10x it is about 26 GiB on a 31 GiB machine, and the unique indexes alone
grow from 2.31 to about 23 GiB. Late events (2% here) probe old partitions' unique indexes at
random and spill to disk. Fix: **cold offload.** Keep 2 to 4 weeks of raw events
in PostgreSQL, export older partitions to Parquet on S3 or to ClickHouse, then
`DETACH PARTITION`. Summaries and timeseries are unaffected because the rollup stays. Old
drill-downs are served from the cold store, and late events past the hot window need a separate
dedup path.

**4. WAL volume.** 437 to 563 bytes per event. At 100K events/s that is 44 to 56 MB/s, or roughly
4 to 5 TB a day, which replicas and backups must absorb. COPY-based ingestion and dropping the
secondary index on cold partitions reduce it; beyond that it is an argument for sharding.

**5. The single compactor.** At saturation the backlog reached 74,383 deltas, 43.1 s old. Reads
stay exact because they sum the deltas, but every read scans the backlog. Fix: compact in
parallel by tenant hash with one advisory lock per shard.

**6. One primary.** When replicas, async ingestion and cold offload are in place and writes
still exceed one node: **shard by tenant.** Every query is already scoped to one tenant, so
routing by `tenant_id` needs no cross-shard queries. The ten largest tenants hold 40% of the
data; they get dedicated database cells so a whale's burst cannot slow anyone else.

## Known gaps, and what I would do with more time

- Minute-level rollup for recent hours (item 1 above). The most valuable missing piece.
- Daily rollup tier, to bring the 90-day timeseries under 5 ms.
- Retention job that detaches and drops partitions older than 90 days. Today they are only
  rejected at ingest.
- Idempotency keyed on `event_id` alone, through a small non-partitioned dedup table with a TTL.
- Size limit on `metadata`, and a `409` when a retry carries a different payload.
- Rate limits and per-tenant quotas, so one tenant cannot use the whole ingest capacity.
- Negative caching for unknown API keys; today each one costs a database call.
- A separate database role for the compactor; it currently uses the admin connection.
- Prometheus metrics and tracing. `/health` exposes pool and compaction lag only.
- API key rotation and management endpoints.
- A benchmark with the client on another machine and a cold-cache run.

## Verification

- `make test`: 101 tests, all against real PostgreSQL in a throwaway `metering_test` database.
  No mocks of the database anywhere.
- `make lint`: `ruff check`, `ruff format --check`, `mypy --strict` over `app`, `scripts` and
  `tests`.
- Six core invariants were verified by breaking the code on purpose and confirming a test fails:

| Deliberate break | Caught by |
|---|---|
| Drop `ORDER BY event_id` from the insert | `tests/test_ingest.py:198` (deadlock) |
| Build the delta from the request instead of `RETURNING` | 4 tests, including `tests/test_ingest.py:154`, `:170`, `:183` |
| Split compaction into two transactions | `tests/test_consistency.py:60` |
| Cursor without the `id` tie-break | 3 tests, including `tests/test_usage_events.py:82` |
| Closed instead of half-open window | `tests/test_usage_summary.py:108` |
| Summary ignores pending deltas | 5 tests, including `tests/test_usage_summary.py:91` |

## Layout

```
app/        main, config, db (pools, tenant transaction), auth, ingest, compactor, usage, cursor, health, migrate
sql/        001_schema.sql (roles, tables, partitions, RLS, grants), dev/demo_tenants.sql
scripts/    seed.py, benchmark.py
tests/      integration tests
benchmarks/ results.md, results.json from the run reported above
```

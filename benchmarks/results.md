# Benchmark results

Run at 2026-12-11T18:06:03+00:00 on 8 CPUs / 31 GiB RAM, PostgreSQL 16.16 (Debian 16.16-1.pgdg13+1), 4 API workers.
The load generator, the API and the database share this machine.

## Dataset

| | |
|---|--:|
| `usage_events` rows (`SELECT count(*)`) | 50,000,000 |
| Rows of the largest tenant (`tenant_1`) | 4,309,402 |
| Event time range | 2026-09-12T17:00:00Z to 2026-12-11T16:59:59Z |
| Weekly partitions | 16 |
| `usage_events` heap | 3.57 GiB |
| `usage_events` indexes | 4.20 GiB |
| `usage_events` total | 7.77 GiB |
| `usage_hourly` rows | 6,805,302 |
| `usage_hourly` total (heap + primary key) | 1.01 GiB |
| Whole database | 8.79 GiB |

| Index on `usage_events` | Size |
|---|--:|
| `btree (tenant_id, occurred_at DESC, id DESC)` | 1.89 GiB |
| `btree (tenant_id, event_id, occurred_at)` | 2.31 GiB |

| Tier | Tenants | Events | Share |
|---|--:|--:|--:|
| enterprise | 10 | 20,007,949 | 40.0% |
| growth | 90 | 17,495,950 | 35.0% |
| starter | 900 | 12,496,101 | 25.0% |

## Method

Before measuring, `pg_prewarm` loads the hot set (2.63 GiB: the rollup and the three newest weekly partitions with their indexes) into shared_buffers, and a 10 s unmeasured mixed load warms the API workers. Results are steady-state; cold-cache behaviour is discussed in the README.

Half of all written batches go to the largest tenant, the rest to a random tenant. 5% of batches are sent twice and 2% of events are up to 10 days late.

## Read latency, one client, no concurrent load

All reads are for the largest tenant. 300 sequential requests each.

| Request | Requests | Req/s | p50 ms | p95 ms | p99 ms | max ms |
|---|--:|--:|--:|--:|--:|--:|
| `GET /v1/usage/summary (30 days)` | 300 | 20.0 | 3.88 | 5.69 | 8.71 | 17.41 |
| `GET /v1/usage/summary (sub-hour edges)` | 300 | 20.0 | 6.56 | 74.01 | 260.47 | 2601.35 |
| `GET /v1/usage/timeseries (90 days, daily)` | 300 | 20.0 | 10.52 | 16.23 | 28.23 | 35.57 |
| `GET /v1/usage/events (first page of 50)` | 300 | 20.0 | 3.21 | 4.69 | 5.9 | 12.61 |
| `GET /v1/usage/events (pages 2-301 by cursor)` | 300 | 20.0 | 3.01 | 4.69 | 5.39 | 32.92 |

## Batch write throughput (closed loop)

Every writer sends its next batch as soon as the previous one is acknowledged. 16 writers (batches of 200) and 0 readers from 6 client processes for 20.03 s.

- Events accepted: **1,554,600** = **77,608.2 events/s**
- Requests: 8,182 = **408.5 req/s**
- Errors: **0**
- Retried duplicates rejected: 81,800
- WAL written: 835.4 MiB = 563 bytes per accepted event
- Compaction backlog at worst: 52,042 pending deltas, oldest 17.13 s

| Request | Requests | Req/s | p50 ms | p95 ms | p99 ms | max ms |
|---|--:|--:|--:|--:|--:|--:|
| `POST /v1/events/batch` | 8,182 | 408.5 | 32.23 | 63.68 | 89.58 | 179.89 |

## Mixed reads and writes at saturation (closed loop)

Every client sends as fast as it gets replies, so the machine is CPU-saturated and latency is mostly time spent queueing. 16 writers (batches of 200) and 32 readers from 6 client processes for 30.18 s.

- Events accepted: **714,600** = **23,675.9 events/s**
- Requests: 8,249 = **273.3 req/s**
- Errors: **0**
- Retried duplicates rejected: 37,000
- WAL written: 377.7 MiB = 554 bytes per accepted event
- Compaction backlog at worst: 74,383 pending deltas, oldest 43.07 s

| Request | Requests | Req/s | p50 ms | p95 ms | p99 ms | max ms |
|---|--:|--:|--:|--:|--:|--:|
| `GET /v1/usage/events (keyset page of 50)` | 1,594 | 52.8 | 65.82 | 146.08 | 305.82 | 1290.84 |
| `GET /v1/usage/summary (30 days)` | 1,583 | 52.4 | 244.87 | 684.88 | 1413.2 | 2093.29 |
| `GET /v1/usage/summary (sub-hour edges)` | 429 | 14.2 | 141.89 | 488.52 | 1066.52 | 1779.19 |
| `GET /v1/usage/timeseries (90 days, daily)` | 885 | 29.3 | 277.27 | 694.76 | 970.22 | 1958.01 |
| `POST /v1/events/batch` | 3,758 | 124.5 | 101.9 | 249.93 | 623.35 | 1935.96 |

## Mixed reads and writes at a fixed arrival rate

Requests arrive on a fixed schedule, 50 batches/s and 200 reads/s, however fast replies come back; latency is measured from the scheduled send time. 16 writers (batches of 200) and 32 readers from 6 client processes for 30.01 s.

- Events accepted: **299,000** = **9,964.2 events/s**
- Requests: 7,573 = **252.4 req/s**
- Errors: **0**
- Retried duplicates rejected: 15,600
- WAL written: 124.6 MiB = 437 bytes per accepted event
- Compaction backlog at worst: 567 pending deltas, oldest 1.37 s

| Request | Requests | Req/s | p50 ms | p95 ms | p99 ms | max ms |
|---|--:|--:|--:|--:|--:|--:|
| `GET /v1/usage/events (keyset page of 50)` | 2,096 | 69.8 | 6.43 | 14.89 | 23.39 | 114.5 |
| `GET /v1/usage/summary (30 days)` | 2,060 | 68.6 | 7.61 | 16.17 | 24.23 | 73.23 |
| `GET /v1/usage/summary (sub-hour edges)` | 622 | 20.7 | 13.34 | 42.59 | 73.69 | 270.39 |
| `GET /v1/usage/timeseries (90 days, daily)` | 1,222 | 40.7 | 15.42 | 28.19 | 40.58 | 78.89 |
| `POST /v1/events/batch` | 1,573 | 52.4 | 16.9 | 47.27 | 95.85 | 623.93 |

## Sub-hour summary ending now, after the load

The load left 1,348,949 raw events of the largest tenant inside the two partial hours of a window ending now. The exact path scans all of them.

| Request | Requests | Req/s | p50 ms | p95 ms | p99 ms | max ms |
|---|--:|--:|--:|--:|--:|--:|
| `GET /v1/usage/summary (26 h 17 min ending now)` | 20 | 0.7 | 1315.52 | 1498.51 | 1586.86 | 1586.86 |

## Integrity after the load

Checked in the database once the compactor had drained.

| | |
|---|--:|
| Rows before | 50,133,600 |
| Rows after | 52,701,800 |
| Rows added | 2,568,200 |
| Distinct events sent | 2,568,200 |
| Events the API reported as accepted | 2,568,200 |
| Retried duplicates rejected | 134,400 |
| Request errors | 0 |
| `SUM(quantity)` over raw events | 4640333032409 |
| `SUM(quantity_sum)` over rollup + deltas | 4640333032409 |
| Exactly once (rows added = distinct sent = accepted) | True |
| Rollup equals raw (quantity and count) | True |

## Query plans

`EXPLAIN (ANALYZE, BUFFERS)` of the statements the API runs, executed as `app_user` with
row-level security active, second execution (warm cache).

### Whale tenant, 30-day summary (usage_hourly + deltas)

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

### Whale tenant, 90-day daily timeseries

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

### Whale tenant, raw event drill-down (first keyset page, 30-day window)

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

### Whale tenant, summary with sub-hour edges ending now (live hour, after the load)

```
GroupAggregate  (cost=5.14..74579.54 rows=4 width=38) (actual time=362.466..396.295 rows=4 loops=1)
  Group Key: m.id
  Buffers: shared hit=25595
  ->  Nested Loop Left Join  (cost=5.14..74579.43 rows=4 width=86) (actual time=0.217..396.275 rows=12 loops=1)
        Join Filter: (u.metric_id = m.id)
        Rows Removed by Join Filter: 36
        Buffers: shared hit=25595
        ->  Index Scan using metrics_pkey on metrics m  (cost=0.13..3.49 rows=4 width=22) (actual time=0.016..0.023 rows=4 loops=1)
              Buffers: shared hit=2
        ->  Materialize  (cost=5.01..74575.19 rows=13 width=66) (actual time=0.050..99.060 rows=12 loops=4)
              Buffers: shared hit=25593
              ->  Subquery Scan on u  (cost=5.01..74575.13 rows=13 width=66) (actual time=0.197..396.228 rows=12 loops=1)
                    Buffers: shared hit=25593
                    ->  Append  (cost=5.01..74575.00 rows=13 width=66) (actual time=0.196..396.224 rows=12 loops=1)
                          Buffers: shared hit=25593
                          ->  HashAggregate  (cost=5.01..5.07 rows=4 width=66) (actual time=0.196..0.198 rows=4 loops=1)
                                Group Key: usage_hourly.metric_id
                                Batches: 1  Memory Usage: 24kB
                                Buffers: shared hit=99
                                ->  Result  (cost=0.56..4.45 rows=75 width=18) (actual time=0.023..0.160 rows=104 loops=1)
                                      One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                      Buffers: shared hit=99
                                      ->  Index Only Scan using usage_hourly_pkey on usage_hourly  (cost=0.56..4.45 rows=75 width=18) (actual time=0.018..0.142 rows=104 loops=1)
                                            Index Cond: ((tenant_id = 1) AND (bucket_hour >= '2026-12-10 16:00:00+00'::timestamp with time zone) AND (bucket_hour < '2026-12-11 18:00:00+00'::timestamp with time zone))
                                            Heap Fetches: 104
                                            Buffers: shared hit=99
                          ->  HashAggregate  (cost=0.02..0.04 rows=1 width=66) (actual time=0.007..0.008 rows=0 loops=1)
                                Group Key: usage_hourly_deltas.metric_id
                                Batches: 1  Memory Usage: 24kB
                                ->  Result  (cost=0.01..0.01 rows=1 width=18) (actual time=0.006..0.007 rows=0 loops=1)
                                      One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                      ->  Seq Scan on usage_hourly_deltas  (cost=0.01..0.01 rows=1 width=18) (actual time=0.005..0.005 rows=0 loops=1)
                                            Filter: ((bucket_hour >= '2026-12-10 16:00:00+00'::timestamp with time zone) AND (bucket_hour < '2026-12-11 18:00:00+00'::timestamp with time zone) AND (tenant_id = 1))
                          ->  Subquery Scan on "*SELECT* 3"  (cost=1436.89..1436.99 rows=4 width=66) (actual time=0.681..0.685 rows=4 loops=1)
                                Buffers: shared hit=386
                                ->  HashAggregate  (cost=1436.89..1436.94 rows=4 width=42) (actual time=0.680..0.682 rows=4 loops=1)
                                      Group Key: usage_events.metric_id
                                      Batches: 1  Memory Usage: 24kB
                                      Buffers: shared hit=386
                                      ->  Result  (cost=0.43..1427.30 rows=1279 width=10) (actual time=0.047..0.585 rows=381 loops=1)
                                            One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                            Buffers: shared hit=386
                                            ->  Index Scan using usage_events_2026w50_tenant_id_occurred_at_id_idx on usage_events_2026w50 usage_events  (cost=0.43..1427.30 rows=1279 width=10) (actual time=0.046..0.549 rows=381 loops=1)
                                                  Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-12-10 15:48:59.91819+00'::timestamp with time zone) AND (occurred_at < '2026-12-10 16:00:00+00'::timestamp with time zone))
                                                  Buffers: shared hit=386
                          ->  Subquery Scan on "*SELECT* 4"  (cost=73131.72..73132.84 rows=4 width=66) (actual time=361.513..395.328 rows=4 loops=1)
                                Buffers: shared hit=25108
                                ->  Finalize GroupAggregate  (cost=73131.72..73132.79 rows=4 width=42) (actual time=361.511..395.326 rows=4 loops=1)
                                      Group Key: usage_events_1.metric_id
                                      Buffers: shared hit=25108
                                      ->  Gather Merge  (cost=73131.72..73132.66 rows=8 width=42) (actual time=361.498..395.308 rows=12 loops=1)
                                            Workers Planned: 2
                                            Workers Launched: 2
                                            Buffers: shared hit=25108
                                            ->  Sort  (cost=72131.70..72131.71 rows=4 width=42) (actual time=355.694..355.697 rows=4 loops=3)
                                                  Sort Key: usage_events_1.metric_id
                                                  Sort Method: quicksort  Memory: 25kB
                                                  Buffers: shared hit=25108
                                                  Worker 0:  Sort Method: quicksort  Memory: 25kB
                                                  Worker 1:  Sort Method: quicksort  Memory: 25kB
                                                  ->  Partial HashAggregate  (cost=72131.61..72131.66 rows=4 width=42) (actual time=355.656..355.659 rows=4 loops=3)
                                                        Group Key: usage_events_1.metric_id
                                                        Batches: 1  Memory Usage: 24kB
                                                        Buffers: shared hit=25094
                                                        Worker 0:  Batches: 1  Memory Usage: 24kB
                                                        Worker 1:  Batches: 1  Memory Usage: 24kB
                                                        ->  Parallel Append  (cost=14676.30..69738.12 rows=319132 width=10) (actual time=113.333..286.342 rows=449518 loops=3)
                                                              Buffers: shared hit=25094
                                                              ->  Result  (cost=14676.30..69738.12 rows=319132 width=10) (actual time=113.332..257.644 rows=449518 loops=3)
                                                                    One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                                                    Buffers: shared hit=25094
                                                                    ->  Parallel Bitmap Heap Scan on usage_events_2026w50 usage_events_2  (cost=14676.30..69738.12 rows=319132 width=10) (actual time=113.328..222.288 rows=449518 loops=3)
                                                                          Recheck Cond: ((tenant_id = 1) AND (occurred_at >= '2026-12-11 18:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 18:05:59.91819+00'::timestamp with time zone))
                                                                          Heap Blocks: exact=6087
                                                                          Buffers: shared hit=25094
                                                                          ->  Bitmap Index Scan on usage_events_2026w50_tenant_id_occurred_at_id_idx  (cost=0.00..14484.81 rows=765918 width=0) (actual time=115.561..115.561 rows=1348554 loops=1)
                                                                                Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-12-11 18:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 18:05:59.91819+00'::timestamp with time zone))
                                                                                Buffers: shared hit=8792
Planning Time: 0.677 ms
Execution Time: 396.537 ms
```

### Whale tenant, summary with sub-hour edges (3 days 4 h 23 min, two weeks ago)

```
GroupAggregate  (cost=13.18..3305.25 rows=4 width=38) (actual time=4.893..4.908 rows=4 loops=1)
  Group Key: m.id
  Buffers: shared hit=2758
  ->  Nested Loop Left Join  (cost=13.18..3305.14 rows=4 width=86) (actual time=0.165..4.893 rows=12 loops=1)
        Join Filter: (u.metric_id = m.id)
        Rows Removed by Join Filter: 36
        Buffers: shared hit=2758
        ->  Index Scan using metrics_pkey on metrics m  (cost=0.13..3.49 rows=4 width=22) (actual time=0.007..0.009 rows=4 loops=1)
              Buffers: shared hit=2
        ->  Materialize  (cost=13.05..3300.90 rows=13 width=66) (actual time=0.039..1.219 rows=12 loops=4)
              Buffers: shared hit=2756
              ->  Subquery Scan on u  (cost=13.05..3300.84 rows=13 width=66) (actual time=0.155..4.866 rows=12 loops=1)
                    Buffers: shared hit=2756
                    ->  Append  (cost=13.05..3300.71 rows=13 width=66) (actual time=0.154..4.863 rows=12 loops=1)
                          Buffers: shared hit=2756
                          ->  HashAggregate  (cost=13.05..13.11 rows=4 width=66) (actual time=0.154..0.156 rows=4 loops=1)
                                Group Key: usage_hourly.metric_id
                                Batches: 1  Memory Usage: 24kB
                                Buffers: shared hit=10
                                ->  Result  (cost=0.56..11.30 rows=233 width=18) (actual time=0.021..0.094 rows=300 loops=1)
                                      One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                      Buffers: shared hit=10
                                      ->  Index Only Scan using usage_hourly_pkey on usage_hourly  (cost=0.56..11.30 rows=233 width=18) (actual time=0.018..0.068 rows=300 loops=1)
                                            Index Cond: ((tenant_id = 1) AND (bucket_hour >= '2026-11-24 14:00:00+00'::timestamp with time zone) AND (bucket_hour < '2026-11-27 17:00:00+00'::timestamp with time zone))
                                            Heap Fetches: 0
                                            Buffers: shared hit=10
                          ->  HashAggregate  (cost=0.02..0.04 rows=1 width=66) (actual time=0.005..0.005 rows=0 loops=1)
                                Group Key: usage_hourly_deltas.metric_id
                                Batches: 1  Memory Usage: 24kB
                                ->  Result  (cost=0.01..0.01 rows=1 width=18) (actual time=0.005..0.005 rows=0 loops=1)
                                      One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                      ->  Seq Scan on usage_hourly_deltas  (cost=0.01..0.01 rows=1 width=18) (actual time=0.003..0.004 rows=0 loops=1)
                                            Filter: ((bucket_hour >= '2026-11-24 14:00:00+00'::timestamp with time zone) AND (bucket_hour < '2026-11-27 17:00:00+00'::timestamp with time zone) AND (tenant_id = 1))
                          ->  Subquery Scan on "*SELECT* 3"  (cost=2308.43..2308.53 rows=4 width=66) (actual time=3.634..3.637 rows=4 loops=1)
                                Buffers: shared hit=1939
                                ->  HashAggregate  (cost=2308.43..2308.48 rows=4 width=42) (actual time=3.633..3.635 rows=4 loops=1)
                                      Group Key: usage_events.metric_id
                                      Batches: 1  Memory Usage: 24kB
                                      Buffers: shared hit=1939
                                      ->  Result  (cost=39.56..2292.53 rows=2119 width=10) (actual time=0.741..3.309 rows=1977 loops=1)
                                            One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                            Buffers: shared hit=1939
                                            ->  Bitmap Heap Scan on usage_events_2026w48 usage_events  (cost=39.56..2292.53 rows=2119 width=10) (actual time=0.740..3.142 rows=1977 loops=1)
                                                  Recheck Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-24 13:01:52.91819+00'::timestamp with time zone) AND (occurred_at < '2026-11-24 14:00:00+00'::timestamp with time zone))
                                                  Heap Blocks: exact=1926
                                                  Buffers: shared hit=1939
                                                  ->  Bitmap Index Scan on usage_events_2026w48_tenant_id_occurred_at_id_idx  (cost=0.00..39.02 rows=2119 width=0) (actual time=0.509..0.509 rows=1977 loops=1)
                                                        Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-24 13:01:52.91819+00'::timestamp with time zone) AND (occurred_at < '2026-11-24 14:00:00+00'::timestamp with time zone))
                                                        Buffers: shared hit=13
                          ->  Subquery Scan on "*SELECT* 4"  (cost=978.87..978.97 rows=4 width=66) (actual time=1.060..1.062 rows=4 loops=1)
                                Buffers: shared hit=807
                                ->  HashAggregate  (cost=978.87..978.92 rows=4 width=42) (actual time=1.059..1.061 rows=4 loops=1)
                                      Group Key: usage_events_1.metric_id
                                      Batches: 1  Memory Usage: 24kB
                                      Buffers: shared hit=807
                                      ->  Result  (cost=0.43..972.34 rows=871 width=10) (actual time=0.020..0.929 rows=800 loops=1)
                                            One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                            Buffers: shared hit=807
                                            ->  Index Scan using usage_events_2026w48_tenant_id_occurred_at_id_idx on usage_events_2026w48 usage_events_1  (cost=0.43..972.34 rows=871 width=10) (actual time=0.017..0.862 rows=800 loops=1)
                                                  Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-27 17:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-11-27 17:24:52.91819+00'::timestamp with time zone))
                                                  Buffers: shared hit=807
Planning Time: 0.820 ms
Execution Time: 5.072 ms
```

### Naive baseline: the same 30-day summary computed from usage_events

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
                          ->  Result  (cost=6128.51..45217.47 rows=140626 width=10) (actual time=85.580..363.324 rows=349485 loops=1)
                                One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                Buffers: shared hit=38287
                                ->  Parallel Bitmap Heap Scan on usage_events_2026w49 usage_events_4  (cost=6128.51..45217.47 rows=140626 width=10) (actual time=67.468..315.640 rows=349485 loops=1)
                                      Recheck Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 19:00:00+00'::timestamp with time zone))
                                      Buffers: shared hit=38287
                                      ->  Bitmap Index Scan on usage_events_2026w49_tenant_id_occurred_at_id_idx  (cost=0.00..6044.12 rows=337503 width=0) (actual time=61.252..61.252 rows=349485 loops=1)
                                            Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 19:00:00+00'::timestamp with time zone))
                                            Buffers: shared hit=1660
                          ->  Result  (cost=6063.91..44838.59 rows=138839 width=10) (actual time=36.867..213.068 rows=335372 loops=1)
                                One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                Buffers: shared hit=37999
                                ->  Parallel Bitmap Heap Scan on usage_events_2026w47 usage_events_2  (cost=6063.91..44838.59 rows=138839 width=10) (actual time=36.829..186.404 rows=335372 loops=1)
                                      Recheck Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 19:00:00+00'::timestamp with time zone))
                                      Buffers: shared hit=37999
                                      ->  Bitmap Index Scan on usage_events_2026w47_tenant_id_occurred_at_id_idx  (cost=0.00..5980.59 rows=333213 width=0) (actual time=30.744..30.745 rows=335372 loops=1)
                                            Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 19:00:00+00'::timestamp with time zone))
                                            Buffers: shared hit=1656
                          ->  Result  (cost=3757.69..41607.88 rows=86011 width=10) (actual time=29.354..157.781 rows=201656 loops=1)
                                One-Time Filter: ((NULLIF(current_setting('app.current_tenant_id'::text, true), ''::text))::integer = 1)
                                Buffers: shared hit=37234
                                ->  Parallel Bitmap Heap Scan on usage_events_2026w46 usage_events_1  (cost=3757.69..41607.88 rows=86011 width=10) (actual time=29.314..141.364 rows=201656 loops=1)
                                      Recheck Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 19:00:00+00'::timestamp with time zone))
                                      Buffers: shared hit=37234
                                      ->  Bitmap Index Scan on usage_events_2026w46_tenant_id_occurred_at_id_idx  (cost=0.00..3706.07 rows=206427 width=0) (actual time=22.049..22.049 rows=201656 loops=1)
                                            Index Cond: ((tenant_id = 1) AND (occurred_at >= '2026-11-11 19:00:00+00'::timestamp with time zone) AND (occurred_at < '2026-12-11 19:00:00+00'::timestamp with time zone))
                                            Buffers: shared hit=997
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

-- Roles ---------------------------------------------------------------------------------------
-- `postgres` owns the schema and runs migrations, the compactor and the seeder.
-- `app_user` serves every API request. It is not a superuser and cannot bypass row-level
-- security. Roles are cluster-wide, so creation is guarded; the password is set by app/migrate.py.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app_user') THEN
        CREATE ROLE app_user LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;
END
$$;

-- Reference data ------------------------------------------------------------------------------
CREATE TABLE metrics (
    id   SMALLINT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    unit TEXT NOT NULL
);

INSERT INTO metrics (id, name, unit) VALUES
    (1, 'call_ms', 'milliseconds'),
    (2, 'stt_ms', 'milliseconds'),
    (3, 'llm_tokens', 'tokens'),
    (4, 'tts_chars', 'characters');

-- Four rows never reach autovacuum's analyze threshold; without statistics the planner assumes 860.
ANALYZE metrics;

CREATE TABLE tenants (
    id           INT PRIMARY KEY,
    slug         TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    api_key_hash BYTEA NOT NULL UNIQUE,
    tier         TEXT NOT NULL CHECK (tier IN ('enterprise', 'growth', 'starter')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- app_user may resolve a key hash to a tenant id but cannot read the tenants table.
CREATE FUNCTION authenticate_api_key(key_hash BYTEA) RETURNS INT
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path = pg_catalog
    AS $$ SELECT id FROM public.tenants WHERE api_key_hash = key_hash $$;

REVOKE ALL ON FUNCTION authenticate_api_key(BYTEA) FROM PUBLIC;

-- Raw events ----------------------------------------------------------------------------------
-- 48 bytes of fixed-width columns per row. quantity is an exact integer in the metric's unit.
-- No foreign keys: tenant_id comes from the authenticated session and metric_id from a
-- validated enum, so a per-row FK lookup and key-share lock would buy nothing on the hot path.
CREATE TABLE usage_events (
    id          BIGINT GENERATED ALWAYS AS IDENTITY,
    tenant_id   INT NOT NULL,
    metric_id   SMALLINT NOT NULL,
    quantity    BIGINT NOT NULL CHECK (quantity > 0),
    event_id    UUID NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL,
    metadata    JSONB,
    -- Idempotency guard. PostgreSQL requires the partition key in every unique constraint.
    CONSTRAINT usage_events_idempotency_key UNIQUE (tenant_id, event_id, occurred_at)
) PARTITION BY RANGE (occurred_at);

-- Keyset-paginated drill-down, newest first.
CREATE INDEX usage_events_tenant_time_idx ON usage_events (tenant_id, occurred_at DESC, id DESC);

-- Creates any missing weekly partition (Monday 00:00 UTC, named by ISO week) that overlaps
-- [start_ts, end_ts). Returns the number created.
CREATE FUNCTION ensure_usage_partitions(start_ts TIMESTAMPTZ, end_ts TIMESTAMPTZ) RETURNS INT
    LANGUAGE plpgsql
    AS $$
DECLARE
    week_start TIMESTAMPTZ := date_trunc('week', start_ts, 'UTC');
    partition_name TEXT;
    created INT := 0;
BEGIN
    WHILE week_start < end_ts LOOP
        partition_name := 'usage_events_' || to_char(week_start AT TIME ZONE 'UTC', 'IYYY"w"IW');
        IF to_regclass(partition_name) IS NULL THEN
            EXECUTE format(
                'CREATE TABLE %I PARTITION OF usage_events FOR VALUES FROM (%L) TO (%L)',
                partition_name, week_start, week_start + interval '168 hours'
            );
            created := created + 1;
        END IF;
        week_start := week_start + interval '168 hours';
    END LOOP;
    RETURN created;
END
$$;

-- Hourly rollup -------------------------------------------------------------------------------
-- Every accepted batch appends its per-hour totals here in the same statement that inserts the
-- events. Append-only, so concurrent writers never contend on a row lock.
CREATE TABLE usage_hourly_deltas (
    delta_id     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id    INT NOT NULL,
    metric_id    SMALLINT NOT NULL,
    bucket_hour  TIMESTAMPTZ NOT NULL,
    quantity_sum BIGINT NOT NULL,
    event_count  BIGINT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
) WITH (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 5000);

CREATE INDEX usage_hourly_deltas_tenant_bucket_idx
    ON usage_hourly_deltas (tenant_id, bucket_hour, metric_id);

-- The compactor folds deltas into this table. Readers sum both.
-- The primary key INCLUDEs the two totals so range reads are index-only: the heap fills in time
-- order across all tenants, so one tenant's 90 days would otherwise touch a heap page per hour.
-- The price is that compactor updates cannot be HOT. Index-only scans need a current visibility
-- map, hence the eager autovacuum thresholds.
CREATE TABLE usage_hourly (
    tenant_id    INT NOT NULL,
    metric_id    SMALLINT NOT NULL,
    bucket_hour  TIMESTAMPTZ NOT NULL,
    quantity_sum BIGINT NOT NULL,
    event_count  BIGINT NOT NULL,
    PRIMARY KEY (tenant_id, bucket_hour, metric_id) INCLUDE (quantity_sum, event_count)
) WITH (autovacuum_vacuum_scale_factor = 0.02, autovacuum_vacuum_insert_scale_factor = 0.02);

-- Tenant isolation ----------------------------------------------------------------------------
-- app_user sees and writes only rows of the tenant named by the transaction-local setting
-- app.current_tenant_id. Unset or empty means NULL, which matches no row.
DO $$
DECLARE
    usage_table TEXT;
BEGIN
    FOREACH usage_table IN ARRAY ARRAY['usage_events', 'usage_hourly_deltas', 'usage_hourly'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', usage_table);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', usage_table);
        EXECUTE format(
            'CREATE POLICY tenant_isolation ON %I TO app_user'
            ' USING (tenant_id = NULLIF(current_setting(''app.current_tenant_id'', true), '''')::int)'
            ' WITH CHECK (tenant_id = NULLIF(current_setting(''app.current_tenant_id'', true), '''')::int)',
            usage_table
        );
    END LOOP;
END
$$;

-- Least privilege: grants are on the partitioned parent only, so partitions (which carry no
-- policy of their own) cannot be queried directly.
GRANT EXECUTE ON FUNCTION authenticate_api_key(BYTEA) TO app_user;
GRANT SELECT ON metrics, usage_hourly TO app_user;
GRANT SELECT, INSERT ON usage_events, usage_hourly_deltas TO app_user;

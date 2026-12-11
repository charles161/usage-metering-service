-- Development and demo only. Applied when DEMO_TENANTS > 0 (docker-compose sets it; a real
-- deployment would not). Keys are derived from the tenant id so reviewers can curl immediately.
CREATE OR REPLACE FUNCTION demo_api_key(tenant_id INT) RETURNS TEXT
    LANGUAGE sql IMMUTABLE
    AS $$
    SELECT 'umk_demo_' || tenant_id || '_'
        || substr(encode(sha256(convert_to('usage-metering-demo:' || tenant_id, 'UTF8')), 'hex'), 1, 24)
$$;

-- Top 1% of ids are enterprise, the next 9% growth, the rest starter.
CREATE OR REPLACE FUNCTION seed_demo_tenants(tenant_count INT) RETURNS VOID
    LANGUAGE sql
    AS $$
    INSERT INTO tenants (id, slug, name, api_key_hash, tier)
    SELECT id,
           'tenant_' || id,
           'Tenant ' || id,
           sha256(convert_to(demo_api_key(id), 'UTF8')),
           CASE WHEN id <= ceil(tenant_count * 0.01) THEN 'enterprise'
                WHEN id <= ceil(tenant_count * 0.10) THEN 'growth'
                ELSE 'starter' END
    FROM generate_series(1, tenant_count) AS id
    ON CONFLICT (id) DO NOTHING
$$;

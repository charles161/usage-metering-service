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

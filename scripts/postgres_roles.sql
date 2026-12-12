-- Two database roles for avalanchedb, run once as the database owner (replace the passwords):
--
--   psql "$ADMIN_URL" -v app_password="'...'" -v readonly_password="'...'" -f scripts/postgres_roles.sql
--
-- avalanchedb_app      reads and writes: the job workers (DATABASE_URL). Cannot change the schema (the owner migrates).
-- avalanchedb_readonly only reads: what requests use (DATABASE_URL_READONLY), so a bug or injection in a read endpoint
--                 cannot change data. The jobs table is read through avalanchedb_app.
CREATE ROLE avalanchedb_app LOGIN PASSWORD :app_password;
CREATE ROLE avalanchedb_readonly LOGIN PASSWORD :readonly_password;

GRANT CONNECT ON DATABASE avalanchedb TO avalanchedb_app, avalanchedb_readonly;
GRANT USAGE ON SCHEMA public TO avalanchedb_app, avalanchedb_readonly;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO avalanchedb_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO avalanchedb_app;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO avalanchedb_readonly;

-- tables added by later migrations (run by the current owner) get the same rights
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO avalanchedb_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO avalanchedb_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO avalanchedb_readonly;

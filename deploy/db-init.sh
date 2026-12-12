#!/bin/sh
# Run by the postgres image once, when the database is first made: create the role the app writes with and the
# read-only one. Tables that later migrations add get the same rights (default privileges in the SQL file).
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    -v app_password="'$APP_DB_PASSWORD'" -v readonly_password="'$READONLY_DB_PASSWORD'" \
    -f /avalanche/postgres_roles.sql

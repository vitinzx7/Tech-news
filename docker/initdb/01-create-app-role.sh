#!/bin/sh
# Creates the unprivileged role the API actually connects with.
#
# POSTGRES_USER in the official image is the cluster superuser. A service that
# ingests untrusted text from feeds and social networks must not hold it: with
# superuser, any SQL injection escalates to command execution on the database
# host via COPY ... FROM PROGRAM, and row-level security can be bypassed.
set -eu

: "${APP_DB_USER:?APP_DB_USER must be set}"
: "${APP_DB_PASSWORD:?APP_DB_PASSWORD must be set}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v app_user="$APP_DB_USER" -v app_password="$APP_DB_PASSWORD" -v db="$POSTGRES_DB" <<'SQL'
CREATE ROLE :"app_user" LOGIN PASSWORD :'app_password';
-- Owning the database and the public schema is what lets Alembic create
-- tables; it grants nothing at the cluster level.
ALTER DATABASE :"db" OWNER TO :"app_user";
ALTER SCHEMA public OWNER TO :"app_user";
SQL

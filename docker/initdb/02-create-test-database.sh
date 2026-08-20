#!/bin/sh
# Creates the database used by the test suite next to the development one, so
# `docker compose up` is the only setup step needed before running pytest.
# Opt-in, so a production stack does not provision an extra database.
set -eu

[ "${CREATE_TEST_DATABASE:-false}" = "true" ] || exit 0

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v db="${POSTGRES_DB}_test" -v owner="$APP_DB_USER" <<'SQL'
CREATE DATABASE :"db" OWNER :"owner";
SQL

#!/usr/bin/env bash
# Repair every database after PostgreSQL moved to an image with a different C library.
# Text sorts differently there, so indexes on text must be rebuilt before the new version is recorded.
# REINDEX blocks writes: stop the API and workers first.
set -euo pipefail
cd "$(dirname "$0")/.."
sql() { docker compose exec -T postgres sh -c 'PGOPTIONS="-c client_min_messages=error" psql -U "$POSTGRES_USER" -d "$1" -XAtq -v ON_ERROR_STOP=1 -c "$2"' sh "$1" "$2"; }

databases=$(sql postgres "SELECT datname FROM pg_database WHERE datallowconn AND datcollversion IS DISTINCT FROM
    pg_database_collation_actual_version(oid)")
for database in $databases; do
  sql "$database" "REINDEX DATABASE \"$database\""
  sql "$database" "ALTER DATABASE \"$database\" REFRESH COLLATION VERSION"
  echo "repaired $database"
done

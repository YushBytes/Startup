#!/usr/bin/env bash
# Prove that a backup restores: back up, restore into a scratch database, compare every row, clean up.
# Usage: scripts/restore-drill.sh [database]     Nothing may write to the database meanwhile.
set -euo pipefail
cd "$(dirname "$0")/.."
database=${1:-startup}
scratch="restore_drill_$$"
sql() { docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$1" -XAtq -v ON_ERROR_STOP=1' sh "$1"; }

# One line per table: name, rows, and a hash of all contents regardless of order.
fingerprint() {
  sql "$1" <<'SQL'
SELECT format('SELECT %L, count(*), coalesce(sum(hashtextextended(t::text, 0)), 0) FROM %I.%I t;',
              tablename, schemaname, tablename)
FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename
\gexec
SQL
}

file=$(bash scripts/backup.sh "$database")
cleanup() {
  docker compose exec -T postgres sh -c 'dropdb -U "$POSTGRES_USER" --if-exists "$1"' sh "$scratch"
  rm -f "$file" "$file.sha256"
}
trap cleanup EXIT

start=$SECONDS
bash scripts/restore.sh "$file" "$scratch"
expected=$(fingerprint "$database")
actual=$(fingerprint "$scratch")
[[ -n $expected ]] || { echo "nothing to compare: $database has no tables" >&2; exit 1; }
diff <(echo "$expected") <(echo "$actual") || { echo "FAIL: the restored data differs" >&2; exit 1; }
echo "$expected" | awk -F'|' '{ rows += $2 } END { printf "ok: %d tables, %d rows match", NR, rows }'
echo ", restored in $((SECONDS - start)) s"

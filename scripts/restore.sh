#!/usr/bin/env bash
# Restore a backup into a NEW database. It never touches an existing one.
# Usage: scripts/restore.sh <backup file> <new database>
set -euo pipefail
cd "$(dirname "$0")/.."
file=${1:?backup file}
database=${2:?new database name}
[[ $database =~ ^[a-z_][a-z0-9_]*$ ]] || { echo "invalid database name" >&2; exit 1; }

(cd "$(dirname "$file")" && sha256sum --check --quiet "$(basename "$file").sha256")
# createdb fails if the database exists, which is the protection we want.
docker compose exec -T postgres sh -c 'createdb -U "$POSTGRES_USER" "$1"' sh "$database"
docker compose exec -T postgres sh -c \
  'pg_restore -U "$POSTGRES_USER" --dbname="$1" --no-owner --exit-on-error --single-transaction' sh "$database" <"$file"
echo "restored into $database"

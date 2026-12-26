#!/usr/bin/env bash
# Back up a database from the Compose PostgreSQL service.
# Usage: scripts/backup.sh [database]     Prints the path of the backup.
# The file holds personal data: keep it encrypted, private and off this machine.
set -euo pipefail
cd "$(dirname "$0")/.."
database=${1:-startup}
umask 077
mkdir -p backups
file="backups/${database}-$(date -u +%Y%m%dT%H%M%SZ).dump"
trap 'rm -f "$file.part"' EXIT

docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" --format=custom --no-owner "$1"' sh "$database" >"$file.part"
# pg_restore reads the whole table of contents, so a truncated file fails here and not on the day it is needed.
docker compose exec -T postgres pg_restore --list <"$file.part" >/dev/null
mv "$file.part" "$file"
(cd backups && sha256sum "$(basename "$file")" >"$(basename "$file").sha256")
echo "$file"

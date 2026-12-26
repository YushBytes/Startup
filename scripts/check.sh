#!/usr/bin/env bash
# Every check CI runs on the code, side by side. Needs: docker compose up -d --wait postgres
set -uo pipefail
cd "$(dirname "$0")/.."
logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT

declare -A pids
start() { local name=$1; shift; "$@" >"$logs/$name" 2>&1 & pids[$name]=$!; }
start lint uv run --no-sync ruff check .
start format uv run --no-sync ruff format --check .
start types uv run --no-sync mypy
start tests uv run --no-sync pytest -q "$@"

status=0
for name in lint format types tests; do
  if wait "${pids[$name]}"; then echo "ok   $name"; else echo "FAIL $name"; status=1; fi
  if [[ $name == tests || $status -ne 0 ]]; then tail -n 40 "$logs/$name"; fi
done
exit $status

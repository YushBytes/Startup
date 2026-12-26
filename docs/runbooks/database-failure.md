# Database failure

**What users see:** every request fails with 500 and `/readyz` returns 503. No committed event is lost: workers retry
until the database returns, and unfinished work is picked up again when its lease expires.

1. Check whether it is down, full or overloaded:
   `docker compose ps postgres` and `docker compose logs --tail 100 postgres`, or the provider's console.
2. **Down:** restart it. Workers and API reconnect by themselves.
3. **Disk full:** add space. Never delete files from the data directory by hand.
4. **Too many connections or slow:** find what is running with
   `SELECT pid, state, now() - xact_start AS age, left(query, 80) FROM pg_stat_activity ORDER BY age DESC NULLS LAST;`
   Cancel a runaway query with `SELECT pg_cancel_backend(pid);`
5. **"Collation version mismatch":** PostgreSQL moved to an image with a different C library, so text indexes may be wrong.
   Stop the API and workers, then run `bash scripts/refresh-collations.sh`. The image in `docker-compose.yml` is pinned to
   prevent this. When you change it on purpose, run the script afterwards.
6. **Data lost or damaged:** stop the API and workers, then follow [restore](restore.md).

**Recovered when** `/readyz` returns 200, `database_up` is 1, and `event_queue_oldest_seconds` is falling.

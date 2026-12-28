# Restore from backup

**Targets, to be confirmed by the founders:** lose at most 24 hours of data with daily backups, and be back within 1 hour. For
less loss, use a managed PostgreSQL with point-in-time recovery.

1. Stop the API and workers, so nothing writes.
2. Choose the newest backup from before the damage.
3. Restore into a new database: `bash scripts/restore.sh backups/FILE.dump startup_restored`. The script checks the file's
   checksum and refuses to overwrite an existing database. Keep the damaged database for investigation.
4. Point `DATABASE_URL` at `startup_restored`.
5. `uv run alembic upgrade head`
6. **Repeat erasures.** People erased after the backup are back. Read them from the damaged database if you can:
   `SELECT user_id FROM erasure_requests WHERE completed_at > 'BACKUP TIME'`. Otherwise use Person 1's records. Person 1
   publishes `user.deletion_requested` for each.
7. `uv run platform-ops search-rebuild`, then start the workers and the API.
8. Compare orders since the backup with the payment provider. Person 1 owns this. Orders placed after the backup are gone here, but the
   money was paid: they are in the provider's list of payments, and their late messages appear as `unknown_order` in
   `GET /api/v1/admin/payment-problems`. Refund them, or ask the buyer to order again. Record payouts made since the backup again, too.

**Practise monthly:** `bash scripts/restore-drill.sh`. CI also runs it on every change.

-- Runs after every migration, as the owner. The artifact service reads hostile files, so its account reaches only its own
-- tables and the event tables: no accounts, orders or audit log. Its events hold IDs and states only.
\set ON_ERROR_STOP on
SELECT :'password' = '' AS missing \gset
\if :missing
  \warn 'Set ARTIFACTS_DATABASE_PASSWORD'
  SELECT 1 / 0;
\endif
SELECT 'CREATE ROLE startup_artifacts' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'startup_artifacts') \gexec
ALTER ROLE startup_artifacts LOGIN PASSWORD :'password';
GRANT SELECT, INSERT, UPDATE ON artifacts, artifact_checks, sandbox_runs TO startup_artifacts;
GRANT SELECT, INSERT, UPDATE ON outbox_events, event_deliveries, periodic_runs TO startup_artifacts;
GRANT SELECT, INSERT, DELETE ON event_subscriptions TO startup_artifacts;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO startup_artifacts;

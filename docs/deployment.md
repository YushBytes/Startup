# Deployment

The team has not chosen a host yet. [`infrastructure/deployment/compose.yml`](../infrastructure/deployment/compose.yml) runs
everything on any Linux server with Docker, and CI tests it. `docker-compose.yml` runs the same image
locally: `docker compose --profile app --profile observability up -d --build --wait`.

| Local address | Service |
| --- | --- |
| http://127.0.0.1:58000/docs | API |
| http://127.0.0.1:59090/alerts | Prometheus |
| http://127.0.0.1:53000 | Grafana, user `admin`, password `startup-local-only` |

## What runs

One image with several roles: the API (default command), `platform-ops worker`, and `alembic upgrade head`. Run at least one
worker. More workers share the load safely. Two services are off until they are switched on: AI (`COMPOSE_PROFILES=ai`) and
files (`COMPOSE_PROFILES=artifacts`).

## Environments

| | local | test | staging | production |
| --- | --- | --- | --- | --- |
| Data | Synthetic | Created and dropped by tests | Synthetic | Real |
| Secrets | `.env` placeholders | Placeholders | Secret manager | Secret manager, different values |
| Refuses `local-only` secrets | No | No | Yes | Yes |

## Settings

Required in staging and production: `APP_ENV`, `DATABASE_URL`, `CORE_ADAPTER`, `PUBLIC_BASE_URL` (https) and
`ANALYTICS_PSEUDONYM_KEY`, `AI_SERVICE_KEY`, `ARTIFACTS_SERVICE_KEY`, `MFA_ENCRYPTION_KEYS` and `SMTP_HOST`. Email needs `SMTP_HOST`, `SMTP_USERNAME`, `SMTP_PASSWORD` and `EMAIL_FROM`. Optional: `CHECKOUT_MINUTES`, `LOG_LEVEL`,
`OTLP_ENDPOINT`, `SEARCH_RANKING`, `WORKER_THREADS`, `WORKER_METRICS_PORT`, `CORS_ORIGINS`, `BREACHED_PASSWORD_CHECK`, and GitHub linking with `GITHUB_CLIENT_ID`,
`GITHUB_CLIENT_SECRET` and `TOKEN_ENCRYPTION_KEY`. Paid orders need a provider and `COMMISSION_BPS`; there is no provider yet ([orders](p1/orders.md)).

The two service keys must differ and have 32 characters or more. `EMAIL_FROM` must be a real sender. `MFA_ENCRYPTION_KEYS`
is a JSON list of Fernet keys. Back it up apart from the database: without it, authenticator apps stop working. The API calls
`api.pwnedpasswords.com`, and `github.com` and `api.github.com` when GitHub linking is on.

**Set `FORWARDED_ALLOW_IPS` to the address of your proxy** ([Uvicorn](https://www.uvicorn.org/settings/#http)). Without it, every
visitor appears to come from the proxy and shares one sign-in limit. Never use `*` when the API can be reached directly:
callers could then invent their address. The API refuses to start with it.

Appoint the first administrator, who must have confirmed their email and turned on two-factor sign-in, with `core-api set-role EMAIL administrator --operator NAME --reason WHY`.

Rotate a secret by creating the new one, deploying it, checking it, then revoking the old one. Do not rotate
`ANALYTICS_PSEUDONYM_KEY` as routine: it breaks the link between past and future activity, and erasure could no longer find
the older activity.

## Two database roles

The server setup above does this by itself. For a managed PostgreSQL, do it by hand.

Let only the migration use the owner of the database. The API and worker need no right to change tables, and without it nobody who
takes them over can switch off the protection of the ledger and the audit log. As the owner, before the first migration:

```sql
CREATE ROLE startup_app LOGIN PASSWORD '...';
ALTER DEFAULT PRIVILEGES GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO startup_app;
ALTER DEFAULT PRIVILEGES GRANT USAGE, SELECT ON SEQUENCES TO startup_app;
```

This covers tables that the same owner makes later. For a database that already has tables, also run the two grants on
`ALL TABLES IN SCHEMA public` and `ALL SEQUENCES IN SCHEMA public`. A backup does not contain the role: create it before you restore.
`uv run python -m tests.walkthrough IMAGE` runs the whole flow this way.

## The artifact service

It has its own database role, `startup_artifacts`, because it reads hostile files. The role reaches only its own tables and the event
tables. [`artifacts-role.sql`](../infrastructure/deployment/artifacts-role.sql) creates it after each migration. It can still write
events, so a break-in could send false ones.

**It refuses to start in staging and production until a file storage is chosen and Person 3 has written its adapter**
([plans](p3/plans.md#b-storage)). Then:

1. Set `COMPOSE_PROFILES=artifacts` (or `ai,artifacts`), `ARTIFACTS_STORAGE` and the settings of that storage. Pass the new names on in
   `compose.yml`.
2. Set `OSV_API_URL=https://api.osv.dev`, or `OPTIONAL_CHECKS='["vulnerabilities"]'` if the founders decide against it.
3. With the AI service, set `ARTIFACTS_API_URL=http://artifacts:8002`.
4. Plan 2 GB of memory more for ClamAV. Its first start takes some minutes.
5. Back up the stored files together with the database.

Builds of uploaded code need isolated machines, which do not exist yet ([list](p3/plans.md#a-sandbox)). Never run them on this server.

## Set up a server

1. Point the domain at the server, install Docker, and clone the repository.
2. `bash scripts/production-env.sh staging api.staging.example.com > .env.production`, then `chmod 600 .env.production`. Fill in the
   image, email and alert settings. Keep a copy of the secrets in a password manager.
3. Put `fullchain.pem` and `privkey.pem` in the `CERTIFICATES` folder, for example with
   `certbot certonly --standalone -d api.staging.example.com`. Copy each renewal there and reload with
   `docker compose -f infrastructure/deployment/compose.yml --env-file .env.production exec proxy nginx -s reload`.
4. Start, and later update, with
   `docker compose -f infrastructure/deployment/compose.yml --env-file .env.production up -d --wait`.
5. Appoint the first administrator, with `exec api core-api set-role ...` as above.
6. Back up daily from cron, then copy the file to storage elsewhere:
   `COMPOSE_FILE=infrastructure/deployment/compose.yml COMPOSE_ENV_FILES=.env.production bash scripts/backup.sh`
7. Send a test alert: `exec alertmanager amtool --alertmanager.url=http://localhost:9093 alert add Test severity=page`.

It already covers TLS, size and rate limits, private `/metrics` and `/api/v1/internal/`, the second database role,
`FORWARDED_ALLOW_IPS`, and alerts by email. Open Grafana through a tunnel: `ssh -L 53000:127.0.0.1:53000 SERVER`.

`bash scripts/test-deployment.sh IMAGE` tries all of this on your computer.

## Another kind of host must provide

- PostgreSQL 17 with `pgvector` and `pg_trgm`, encrypted storage, and daily backups kept apart from the database.
- TLS, request size limits (1 MB, and 200 MB below `/api/v1/artifacts`, sent on without buffering) and rate limits in front of the API. `POST /api/v1/analytics/events` accepts anonymous callers,
  so it needs a limit per address. The API limits `/api/v1/auth/` itself.
- `/api/v1/internal/` must not be reachable from the internet.
- **`/metrics` must not be reachable from the internet**, nor the workers' ports 9100 and 9101.

## Release

1. Merge to `main` with CI passing.
2. Push a version tag, for example `v0.2.0`. The release workflow builds the image, scans it, and publishes it to the GitHub
   container registry with an SBOM.
3. In staging: run the migration, deploy the workers, then the API. Check `/readyz` and the dashboard.
4. Repeat in production.

Migrations must work with the previous version of the code still running. Add first, deploy, and remove only in a later
release. That is what makes rolling back safe.

## Roll back

Deploy the previous image tag. Leave the schema as it is. See [the runbook](runbooks/deployment-failure.md).

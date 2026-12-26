# Startup

A marketplace where developers publish software and customers find, assess, buy and use it.

Four people own four parts of one platform. This repository currently holds two of them:

- **Person 1**: accounts, sign-in and roles ([accounts and access](docs/p1/security.md)). Projects and orders come later.
- **Person 4**: infrastructure, events, search, analytics, moderation operations, observability and governance
  ([handover](docs/p4/handover.md)).

Persons 2 and 3: start with [what you connect to](docs/contracts/core-http.md).

## Set up

You need Docker and [uv](https://docs.astral.sh/uv/). uv installs the right Python.

```bash
cp .env.example .env
uv sync --all-packages
docker compose up -d --wait postgres
uv run alembic upgrade head
```

Run the API with `uv run uvicorn core_api.app:create_app --factory --reload`, then open http://127.0.0.1:8000/docs. Emails
are printed in its terminal. To become administrator, sign up, confirm your email and turn on two-factor sign-in
(`/api/v1/me/mfa/start`). Then appoint yourself with:

```bash
uv run core-api set-role you@example.com administrator --operator you --reason "local setup"
```

To run the whole system in containers, with the API, worker, Prometheus and Grafana:

```bash
docker compose --profile app --profile observability up -d --build --wait
```

## Check your change

```bash
bash scripts/check.sh   # lint, format, types and tests, the same as CI
```

Tests create and drop their own `startup_test_*` databases. They do not touch your development data.

## Where things are

| Path | Contents |
| --- | --- |
| `packages/event-contracts` | Event envelope and catalogue ([contract](docs/contracts/events.md)) |
| `packages/common-utils` | Settings, database, logging, tracing and HTTP conventions |
| `packages/core-api` | Accounts, sign-in, roles, and the process that serves every route |
| `packages/platform-ops` | Events worker, search, moderation, notifications, analytics, governance |
| `infrastructure`, `scripts` | Image, monitoring, backups |
| `migrations` | One Alembic history for the whole platform |
| `docs/contracts` | What the four modules expect from each other |
| `docs/adr` | Decisions and the reasons for them |
| `docs/runbooks`, `docs/deployment.md` | Operating the platform |

## Working rules

- Branch from `main` as `feat/pX-short-description` and open a pull request. Do not push to `main`.
- Never commit `.env`, credentials or customer data.
- Before adding a migration, pull `main` and run `uv run alembic heads`. There must be exactly one head.

Person 4's modules were built with AI assistance (Claude Code).

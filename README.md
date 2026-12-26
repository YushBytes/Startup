# Startup

A marketplace where developers publish software and customers find, assess, buy and use it.

Four people own four parts of one platform. This repository currently holds **Person 4's** part: infrastructure,
events, search, analytics, moderation operations, observability and governance. See
[the handover](docs/p4/handover.md) for what is built, what was measured, and what it still needs from others.

## Set up

You need Docker and [uv](https://docs.astral.sh/uv/). uv installs the right Python.

```bash
cp .env.example .env
uv sync --all-packages
docker compose up -d --wait postgres
uv run alembic upgrade head
```

Run the API with `uv run uvicorn core_api.app:create_app --factory --reload`, then open http://127.0.0.1:8000/docs.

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
| `packages/core-api` | Person 1's API: the process that serves every route |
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

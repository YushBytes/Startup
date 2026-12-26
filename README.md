# Startup

A marketplace where developers publish software and customers find, assess, buy and use it.

Four people own four parts of one platform. This repository currently holds **Person 4's** part: infrastructure,
events, search, analytics, moderation operations, observability and governance. See
[the plan](docs/p4/plan.md) for what is built.

## Set up

You need Docker and [uv](https://docs.astral.sh/uv/). uv installs the right Python.

```bash
cp .env.example .env
uv sync --all-packages
docker compose up -d --wait postgres
uv run alembic upgrade head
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
| `packages/common-utils` | Configuration and database conventions |
| `migrations` | One Alembic history for the whole platform |
| `docs/adr` | Decisions and the reasons for them |

## Working rules

- Branch from `main` as `feat/pX-short-description` and open a pull request. Do not push to `main`.
- Never commit `.env`, credentials or customer data.
- Before adding a migration, pull `main` and run `uv run alembic heads`. There must be exactly one head.

Person 4's modules were built with AI assistance (Claude Code).

# Telemetry contract

Status: **proposed by Person 4, in use by Person 2, awaiting review by Person 3.**

Call `setup_logging` and `setup_tracing` at start-up, and `common_utils.web.install(app)` on every FastAPI app. That gives
JSON logs with secrets scrubbed, a correlation ID on every request, request metrics, tracing and the shared error format.
Consumers run by `platform_ops.worker` get the same.

Rules: never log passwords, tokens, private code, prompts or personal data. Never use an ID as a metric label.

| Metric | Type | Labels | Owner |
| --- | --- | --- | --- |
| `ai_requests_total` | counter | `provider`, `task`, `outcome` (`ok`, `error`, `invalid`) | Person 2 |
| `ai_cost_usd_total` | counter | `provider`, `task` | Person 2 |
| `ai_request_duration_seconds` | histogram | `provider`, `task` | Person 2 |
| `scanner_runs_total` | counter | `scanner`, `outcome` (`passed`, `failed`, `error`) | Person 3 |
| `scanner_database_updated_seconds` | gauge, Unix time | `scanner` | Person 3 |

Alerts for these already exist and start working when the metrics appear.

# Service objectives

Starting proposals, to be adjusted once there is real traffic.

| Objective | Target over 28 days | Measured by |
| --- | --- | --- |
| API requests that do not fail with 5xx | 99.5% | `http_requests_total` |
| API requests under 1 second | 95% on every route | `http_request_duration_seconds` |
| Events handled within 5 minutes | 99% | `event_queue_oldest_seconds` |
| Dead deliveries looked at | Within one working day | `event_queue_depth{status="dead"}` |

`page` alerts mean users are affected now. `ticket` alerts wait for working hours. Alerts appear in Prometheus and on the
Grafana dashboard. Sending them to people needs a channel, which the team has not chosen yet.

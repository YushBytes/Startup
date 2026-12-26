# Refused requests and account abuse

`AccessDeniedSpike` counts responses with 401, 403 and 429.

1. Find the routes: `sum by (route, status) (increase(http_requests_total{status=~"401|403|429"}[10m]))`.
2. **Mostly 401 on every route, just after a release:** sign-in is broken. Follow [deployment failure](deployment-failure.md).
3. **401 on sign-in, or 403 on admin routes:** someone may be guessing passwords or probing. Block the source at the proxy.
   Tell Person 1, who owns accounts.
4. **429 on reports:** one person is mass-reporting. Read their cases before acting. The limit already holds them back.
5. If an account was taken over, Person 1 suspends it and ends its sessions. Then read what it did:
   `GET /api/v1/admin/audit?actor=USER_ID`.

Nothing bans an account automatically. A moderator decides, with a reason, and the person can appeal.

# Deployment failure

1. Compare the start of the errors with the last deployment. If they match, roll back first and investigate later.
2. Roll back by deploying the previous image tag ([deployment guide](../deployment.md)). Migrations are written so the
   previous version still runs against the new schema. Do not downgrade the schema in production.
3. If the container never starts, read its first log lines. Refused configuration names the setting, not its value.
4. If a migration failed, nothing was applied: PostgreSQL rolls the whole migration back. Fix it and deploy again.

**Recovered when** `/readyz` returns 200 on every instance and the error rate is back to normal for 15 minutes.

#!/usr/bin/env bash
# Print settings for a new staging or production server, with fresh secrets.
# Usage: scripts/production-env.sh staging api.staging.example.com > .env.production
# Then fill in the empty values. Keep a copy in your password manager, never in Git.
set -euo pipefail
environment=${1:?staging or production}
domain=${2:?domain of the API}
[[ $environment == staging || $environment == production ]] || { echo "staging or production" >&2; exit 1; }
secret() { openssl rand -hex 32; }

cat <<ENV
APP_ENV=$environment
SERVER_NAME=$domain
PUBLIC_BASE_URL=https://$domain
APP_IMAGE=
CERTIFICATES=/etc/startup/certificates

SMTP_HOST=
SMTP_PORT=587
SMTP_USERNAME=
SMTP_PASSWORD=
EMAIL_FROM=
# Who receives alerts
ALERT_EMAIL=

POSTGRES_PASSWORD=$(secret)
APP_DATABASE_PASSWORD=$(secret)
ARTIFACTS_DATABASE_PASSWORD=$(secret)
ANALYTICS_PSEUDONYM_KEY=$(secret)
AI_SERVICE_KEY=$(secret)
ARTIFACTS_SERVICE_KEY=$(secret)
MFA_ENCRYPTION_KEYS='["$(openssl rand -base64 32 | tr '+/' '-_')"]'
GRAFANA_PASSWORD=$(secret)
ENV

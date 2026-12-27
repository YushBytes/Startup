#!/usr/bin/env bash
# Start the production setup on this computer with a throwaway certificate and mail server, and attack it a little.
# Usage: scripts/test-deployment.sh IMAGE     Removes everything it created.
set -euo pipefail
cd "$(dirname "$0")/.."
image=${1:?image}
work=$(mktemp -d ./.deployment-test.XXXXXX)
export COMPOSE_NAME=startup-deployment-test
# Git Bash on Windows would rewrite the paths meant for containers.
docker() { MSYS_NO_PATHCONV=1 command docker "$@"; }
compose() { docker compose -f infrastructure/deployment/compose.yml --env-file "$work/env" "$@"; }
cleanup() {
  status=$?
  [[ $status == 0 ]] || compose logs --tail 30 2>&1 | tail -120 || true
  docker rm --force startup-deployment-test-mail >/dev/null 2>&1 || true
  compose down --volumes --timeout 5 >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT
fail() { echo "FAIL: $1" >&2; exit 1; }

MSYS_NO_PATHCONV=1 openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=localhost" -addext "subjectAltName=DNS:localhost" \
  -keyout "$work/privkey.pem" -out "$work/fullchain.pem" 2>/dev/null
bash scripts/production-env.sh staging localhost >"$work/env"
cat >>"$work/env" <<ENV
APP_IMAGE=$image
CERTIFICATES=$(pwd -W 2>/dev/null || pwd)/${work#./}
SMTP_HOST=mail
SMTP_PORT=2525
EMAIL_FROM=no-reply@staging.example
ALERT_EMAIL=on-call@staging.example
ALERT_SMTP_TLS=false
HTTP_PORT=127.0.0.1:58080
HTTPS_PORT=127.0.0.1:58443
GRAFANA_PORT=58300
ENV
compose up -d --wait --quiet-pull >/dev/null 2>&1 || fail "the system did not start"
echo "ok  started with staging settings and fresh secrets"

site=https://localhost:58443
status() { curl --silent --cacert "$work/fullchain.pem" --output /dev/null --write-out '%{http_code}' "$@"; }
expect() { local got; got=$(status "${@:2}"); [[ $got == "$1" ]] || fail "$got, not $1: ${*:2}"; }

expect 200 "$site/readyz"
expect 200 "$site/api/v1/search?q=x"
expect 308 http://localhost:58080/readyz
echo "ok  answers over HTTPS and redirects HTTP"

for path in /metrics /api/v1/internal/downloads /api/v1/%69nternal/downloads //api/v1/internal/downloads \
  /api/v1/me/../internal/downloads; do
  expect 404 --path-as-is -X POST "$site$path"
  answer=$(curl --silent --cacert "$work/fullchain.pem" --path-as-is -X POST "$site$path")
  [[ $answer != *correlation_id* ]] || fail "$path reached the API"
done
echo "ok  internal routes and metrics are closed to the internet"

head -c 2000000 /dev/zero >"$work/large"
expect 413 --data-binary "@$work/large" "$site/api/v1/reports"
codes=$(seq 60 | xargs -P 20 -I{} curl --silent --cacert "$work/fullchain.pem" --output /dev/null \
  --write-out '%{http_code}\n' -X POST -H 'Content-Type: application/json' -d '{"events": []}' \
  "$site/api/v1/analytics/events")
grep -q 429 <<<"$codes" || fail "a flood of anonymous events was not limited"
echo "ok  refuses large bodies and floods"

password=$(sed -n 's/^APP_DATABASE_PASSWORD=//p' "$work/env")
app_sql() { compose exec -T -e PGPASSWORD="$password" postgres psql -h 127.0.0.1 -U startup_app -d startup "$@"; }
[[ $(app_sql -Atc "SELECT count(*) FROM audit_log") == 0* ]] || fail "the application role cannot read"
refusal=$(app_sql -c "ALTER TABLE audit_log DISABLE TRIGGER ALL" 2>&1 || true)
grep -q "must be owner" <<<"$refusal" || fail "the application role can change tables: $refusal"
known=$(compose exec -T api env)
[[ $known == *APP_ENV=staging* ]] || fail "could not read the API's settings"
[[ $known != *"$(sed -n 's/^POSTGRES_PASSWORD=//p' "$work/env")"* ]] || fail "the API knows the owner's password"
echo "ok  the application cannot switch off the audit log's protection"

docker run --detach --name startup-deployment-test-mail --network startup-deployment-test_inside --network-alias mail \
  "$image" python -c '
import socketserver
class Mail(socketserver.StreamRequestHandler):
    def handle(self):
        self.wfile.write(b"220 mail\r\n")
        while line := self.rfile.readline():
            print(line.decode().strip(), flush=True)
            if line[:4].upper() == b"DATA":
                self.wfile.write(b"354 go\r\n")
                while (line := self.rfile.readline()) != b".\r\n": print(line.decode().strip(), flush=True)
            self.wfile.write(b"250 ok\r\n")
socketserver.ThreadingTCPServer(("", 2525), Mail).serve_forever()' >/dev/null
# promtool tests the rules and their delays. This tests the rest of the way to a person.
managers=$(compose exec -T prometheus wget -qO- http://localhost:9090/api/v1/alertmanagers)
[[ $managers == *alertmanager:9093* ]] || fail "Prometheus does not know the alertmanager"
compose exec -T alertmanager amtool --alertmanager.url=http://localhost:9093 alert add DeploymentTest severity=page
for _ in $(seq 30); do
  mail=$(docker logs startup-deployment-test-mail 2>&1)
  grep -q DeploymentTest <<<"$mail" && break
  sleep 1
done
grep -q "on-call@staging.example" <<<"$mail" && grep -q DeploymentTest <<<"$mail" || fail "no alert email arrived"
echo "ok  an alert reaches a person by email"

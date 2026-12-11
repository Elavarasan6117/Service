#!/usr/bin/env bash
# Hostinger VPS deploy helper for the Chennai Serviceability stack.
#
# Run from the project root on the VPS:
#     bash hostinger/deploy.sh
#
# Safe to run again after an update. It checks the configuration, rebuilds the
# images and restarts the stack. It does not delete any data.
set -euo pipefail

cd "$(dirname "$0")/.."

COMPOSE=(docker compose -f docker-compose.yml -f hostinger/docker-compose.hostinger.yml)
LOCAL_HEALTH_URL="http://127.0.0.1:8080/health"

die()  { echo "ERROR: $*" >&2; exit 1; }
info() { echo "==> $*"; }

# Read one KEY=value from .env without sourcing it. Some values, such as
# MAP_TILE_ATTRIBUTION, contain characters the shell would interpret.
get_env() {
  # || true: a missing key yields an empty value, which the checks below report.
  { grep -E "^$1=" .env | tail -n 1 | cut -d= -f2- \
    | sed -e 's/[[:space:]]*#.*$//' -e 's/\r$//' -e 's/^"//' -e 's/"$//'; } || true
}

# ---------------------------------------------------------------------------
# 1. Tools
# ---------------------------------------------------------------------------
command -v docker >/dev/null 2>&1 || die "Docker is not installed. Install Docker Engine and the Compose plugin, then run this again."
docker compose version >/dev/null 2>&1 || die "The Docker Compose plugin is missing (docker compose version failed)."
docker info >/dev/null 2>&1 || die "The Docker daemon is not reachable. Start Docker, or run this with sudo / add your user to the docker group."
command -v curl >/dev/null 2>&1 || die "curl is required for the health check."

# ---------------------------------------------------------------------------
# 2. Configuration
# ---------------------------------------------------------------------------
if [ ! -f .env ]; then
  cp hostinger/.env.hostinger.example .env
  chmod 600 .env
  die "Created .env from hostinger/.env.hostinger.example. Edit .env (domain, secrets, Google keys), then run: bash hostinger/deploy.sh"
fi
chmod 600 .env

# Only KEY=value lines count. Comments may mention REPLACE_ without being a placeholder.
placeholders="$(grep -nE '^[A-Za-z_]+=.*REPLACE_' .env || true)"
if [ -n "$placeholders" ]; then
  die "Replace these placeholder values in .env first:"$'\n'"$placeholders"
fi

[ "$(get_env ENVIRONMENT)" = "production" ]     || die "ENVIRONMENT must be production in .env"
[ "$(get_env DEBUG)" = "false" ]                || die "DEBUG must be false in .env"
[ "$(get_env ENABLE_API_DOCS)" = "false" ]      || die "ENABLE_API_DOCS must be false in .env"
[ "$(get_env FORCE_HTTPS)" = "true" ]           || die "FORCE_HTTPS must be true in .env"
[ "$(get_env HTTP_PORT)" = "127.0.0.1:8080" ]   || die "HTTP_PORT must stay 127.0.0.1:8080 (Caddy is the public entry point)"

domain="$(get_env APP_DOMAIN)"
[ -n "$domain" ] || die "APP_DOMAIN is empty in .env"
case "$domain" in
  http://*|https://*|*/*) die "APP_DOMAIN must be a bare host name such as example.com (no scheme, no path)" ;;
esac

secret="$(get_env SECRET_KEY)"
[ "${#secret}" -ge 32 ] || die "SECRET_KEY must be at least 32 characters"

admin_pw="$(get_env BOOTSTRAP_ADMIN_PASSWORD)"
[ "${#admin_pw}" -ge 12 ] || die "BOOTSTRAP_ADMIN_PASSWORD must be at least 12 characters"

[ -n "$(get_env GOOGLE_MAPS_API_KEY)" ]        || die "GOOGLE_MAPS_API_KEY is empty (server key, required in production)"
[ -n "$(get_env VITE_GOOGLE_MAPS_API_KEY)" ]   || die "VITE_GOOGLE_MAPS_API_KEY is empty (browser key, needed for the map)"

# ---------------------------------------------------------------------------
# 3. Frontend build input
# The stock frontend Dockerfile only receives VITE_API_BASE_URL. Vite reads
# frontend/.env.production during the build, so the browser key is written here.
# This file holds only public browser values. It is git-ignored (.env.*).
# ---------------------------------------------------------------------------
info "Writing frontend/.env.production (browser-public values only)"
umask 077
printf 'VITE_API_BASE_URL=%s\nVITE_GOOGLE_MAPS_API_KEY=%s\n' \
  "$(get_env VITE_API_BASE_URL)" "$(get_env VITE_GOOGLE_MAPS_API_KEY)" > frontend/.env.production

# ---------------------------------------------------------------------------
# 4. Build and start
# ---------------------------------------------------------------------------
info "Building images (the first build takes several minutes)"
"${COMPOSE[@]}" build --pull

info "Starting the stack"
"${COMPOSE[@]}" up -d

# ---------------------------------------------------------------------------
# 5. Health check through nginx on loopback
# ---------------------------------------------------------------------------
info "Waiting for the backend to answer on $LOCAL_HEALTH_URL"
healthy=0
for _ in $(seq 1 60); do
  if curl -fsS -o /dev/null "$LOCAL_HEALTH_URL" 2>/dev/null; then
    healthy=1
    break
  fi
  sleep 3
done

if [ "$healthy" -ne 1 ]; then
  echo "--- backend log (last 80 lines) ---" >&2
  "${COMPOSE[@]}" logs --tail=80 backend >&2 || true
  die "The backend did not become healthy. The log above names the cause. The production config check lists every problem at once."
fi

info "Backend is healthy"
echo
echo "Deployed. Public site: https://$domain"
echo "  The HTTPS certificate is issued on the first request, once DNS for $domain points to this server."
echo "  If the site is not reachable yet, check DNS and that ports 80 and 443 are open, then:"
echo "      ${COMPOSE[*]} logs caddy"
echo
echo "First deploy only: create the admin account and warehouse (no synthetic locations):"
echo "      ${COMPOSE[*]} exec backend python scripts/seed.py"
echo
echo "Load the real service locations through the importer in the admin UI. Do not use --demo in production."

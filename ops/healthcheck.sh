#!/usr/bin/env bash
# ScenariGo Linux Health-Check CLI Probe
# Verifies HTTP /health availability, response latency, Docker container health,
# and PostgreSQL readiness. Emits structured JSON to stdout (and optionally JSONL file).
# Exit codes: 0 = healthy, 1 = degraded or unreachable.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
COMPOSE_FILE="${REPO_ROOT}/docker-compose.yml"
ENV_FILE="${REPO_ROOT}/.env"

# Load defaults from .env if present (without overriding explicit shell env vars)
if [[ -f "${ENV_FILE}" ]]; then
  while IFS='=' read -r key value; do
    [[ -z "${key}" || "${key}" =~ ^[[:space:]]*# ]] && continue
    key="$(echo "${key}" | xargs)"
    value="$(echo "${value}" | xargs)"
    if [[ -z "${!key:-}" ]]; then
      export "${key}=${value}"
    fi
  done < "${ENV_FILE}"
fi

URL="http://127.0.0.1:${NGINX_PORT:-8088}/health"
OUTPUT_FILE=""
TIMEOUT_SEC="5"
SKIP_DOCKER="false"

usage() {
  cat <<'EOF'
Usage: ops/healthcheck.sh [OPTIONS]

Options:
  --url URL              Health endpoint URL (default: http://127.0.0.1:${NGINX_PORT:-8088}/health)
  --compose-file PATH    Path to docker-compose.yml (default: <repo>/docker-compose.yml)
  --output PATH          Append compact JSON status record to JSONL file
  --timeout SECONDS      HTTP request timeout in seconds (default: 5)
  --skip-docker          Skip Docker container and pg_isready checks
  -h, --help             Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --url)
      URL="$2"
      shift 2
      ;;
    --compose-file)
      COMPOSE_FILE="$2"
      shift 2
      ;;
    --output)
      OUTPUT_FILE="$2"
      shift 2
      ;;
    --timeout)
      TIMEOUT_SEC="$2"
      shift 2
      ;;
    --skip-docker)
      SKIP_DOCKER="true"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[ERROR] Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

PYTHON_BIN=""
for candidate in \
  python3 \
  python \
  "${REPO_ROOT}/codebase/backend/.venv/bin/python" \
  "${REPO_ROOT}/codebase/backend/.venv/Scripts/python.exe"; do
  if command -v "${candidate}" >/dev/null 2>&1 && "${candidate}" --version >/dev/null 2>&1; then
    PYTHON_BIN="${candidate}"
    break
  fi
done
if [[ -z "${PYTHON_BIN}" ]]; then
  echo "[ERROR] python3 or python is required to format JSON output." >&2
  exit 2
fi

# 1. Probe HTTP /health endpoint
TMP_BODY="$(mktemp)"
trap 'rm -f "${TMP_BODY}"' EXIT

CURL_META=""
CURL_EXIT=0
if CURL_META="$(curl -sS --max-time "${TIMEOUT_SEC}" -o "${TMP_BODY}" -w "%{http_code}|%{time_total}" "${URL}" 2>&1)"; then
  CURL_EXIT=0
else
  CURL_EXIT=$?
fi

HTTP_STATUS="0"
TIME_TOTAL="0"
CURL_ERROR=""
if [[ "${CURL_EXIT}" -eq 0 ]]; then
  HTTP_STATUS="${CURL_META%%|*}"
  TIME_TOTAL="${CURL_META##*|}"
else
  CURL_ERROR="${CURL_META}"
fi

# 2. Inspect Docker containers and PostgreSQL readiness (unless skipped)
PG_CONTAINER_STATE="skipped"
BACKEND_CONTAINER_STATE="skipped"
NGINX_CONTAINER_STATE="skipped"
PG_READY_STATE="skipped"

inspect_service_state() {
  local service_name="$1"
  local cid
  cid="$(docker compose -f "${COMPOSE_FILE}" ps -q "${service_name}" 2>/dev/null || true)"
  if [[ -z "${cid}" ]]; then
    echo "missing"
    return
  fi
  docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "${cid}" 2>/dev/null || echo "unknown"
}

if [[ "${SKIP_DOCKER}" != "true" ]]; then
  if command -v docker >/dev/null 2>&1 && [[ -f "${COMPOSE_FILE}" ]]; then
    PG_CONTAINER_STATE="$(inspect_service_state postgres)"
    BACKEND_CONTAINER_STATE="$(inspect_service_state backend)"
    NGINX_CONTAINER_STATE="$(inspect_service_state nginx)"

    if docker compose -f "${COMPOSE_FILE}" exec -T postgres \
      pg_isready -U "${POSTGRES_USER:-scenarigo}" -d "${POSTGRES_DB:-scenarigo}" >/dev/null 2>&1; then
      PG_READY_STATE="ready"
    else
      PG_READY_STATE="unreachable"
    fi
  else
    PG_CONTAINER_STATE="docker_unavailable"
    BACKEND_CONTAINER_STATE="docker_unavailable"
    NGINX_CONTAINER_STATE="docker_unavailable"
    PG_READY_STATE="docker_unavailable"
  fi
fi

# 3. Assemble validated JSON payload and determine POSIX exit status
HEALTH_BODY="$(cat "${TMP_BODY}")"
JSON_RESULT="$(HEALTH_BODY="${HEALTH_BODY}" "${PYTHON_BIN}" - "${URL}" "${HTTP_STATUS}" "${TIME_TOTAL}" "${CURL_ERROR}" \
  "${SKIP_DOCKER}" "${PG_CONTAINER_STATE}" "${BACKEND_CONTAINER_STATE}" "${NGINX_CONTAINER_STATE}" "${PG_READY_STATE}" <<'PYEOF'
import datetime
import json
import os
import sys

(
    url,
    http_status_raw,
    time_total_raw,
    curl_error,
    skip_docker_raw,
    pg_state,
    backend_state,
    nginx_state,
    pg_ready,
) = sys.argv[1:]

http_status = int(http_status_raw) if http_status_raw.isdigit() else 0
try:
    latency_ms = round(float(time_total_raw) * 1000.0, 2)
except ValueError:
    latency_ms = 0.0

skip_docker = skip_docker_raw == "true"

body_text = os.environ.get("HEALTH_BODY", "").strip()
api_status = "unreachable"
db_backend = "unknown"
db_healthy = False
api_error = curl_error or None

if body_text:
    try:
        parsed = json.loads(body_text)
        api_status = str(parsed.get("status", "unknown"))
        db_info = parsed.get("database") or {}
        db_backend = str(db_info.get("backend", "unknown"))
        db_healthy = bool(db_info.get("healthy", False))
        if db_info.get("error"):
            api_error = str(db_info["error"])
    except json.JSONDecodeError:
        api_status = "invalid_json"
        api_error = "Non-JSON response returned by /health"

http_ok = http_status == 200 and api_status == "ok" and db_healthy
docker_ok = skip_docker or (
    pg_state in {"healthy", "running"}
    and backend_state in {"healthy", "running"}
    and nginx_state in {"healthy", "running"}
    and pg_ready == "ready"
)

if http_ok and docker_ok:
    overall_status = "ok"
elif http_status == 0:
    overall_status = "down"
else:
    overall_status = "degraded"

payload = {
    "timestamp_utc": datetime.datetime.now(datetime.UTC).isoformat(),
    "overall_status": overall_status,
    "url": url,
    "http_status": http_status,
    "latency_ms": latency_ms,
    "api_status": api_status,
    "database": {
        "backend": db_backend,
        "healthy": db_healthy,
        "pg_isready": pg_ready,
    },
    "containers": {
        "postgres": pg_state,
        "backend": backend_state,
        "nginx": nginx_state,
    },
    "error": api_error,
}

print(json.dumps(payload))
PYEOF
)"

echo "${JSON_RESULT}"

if [[ -n "${OUTPUT_FILE}" ]]; then
  mkdir -p "$(dirname "${OUTPUT_FILE}")"
  echo "${JSON_RESULT}" >> "${OUTPUT_FILE}"
fi

OVERALL="$("${PYTHON_BIN}" -c 'import json, sys; print(json.loads(sys.argv[1])["overall_status"])' "${JSON_RESULT}")"
if [[ "${OVERALL}" == "ok" ]]; then
  exit 0
fi
exit 1

#!/usr/bin/env bash

set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:5000}"
LOG_FILE="${LOG_FILE:-demo_server.log}"

if command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="python3"
else
  PYTHON_BIN="python"
fi

SERVER_PID=""

cleanup() {
  if [[ -n "${SERVER_PID}" ]] && kill -0 "${SERVER_PID}" >/dev/null 2>&1; then
    kill "${SERVER_PID}" >/dev/null 2>&1 || true
  fi
}

open_url() {
  local url="$1"
  case "$(uname -s)" in
    Darwin*)
      open "${url}"
      ;;
    CYGWIN*|MINGW*|MSYS*)
      cmd.exe /c start "" "${url}" >/dev/null 2>&1
      ;;
    *)
      xdg-open "${url}" >/dev/null 2>&1
      ;;
  esac
}

trap cleanup EXIT INT TERM

echo "Starting Flask server..."
"${PYTHON_BIN}" app.py >"${LOG_FILE}" 2>&1 &
SERVER_PID=$!

echo "Waiting for ${BASE_URL}/health ..."
for _ in $(seq 1 60); do
  if curl -fsS "${BASE_URL}/health" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

if ! curl -fsS "${BASE_URL}/health" >/dev/null 2>&1; then
  echo "Server did not become healthy. Check ${LOG_FILE}."
  exit 1
fi

echo "Starting demo run..."
start_payload="$(curl -fsS -X POST "${BASE_URL}/demo/start")"

echo "${start_payload}" > demo_matching.json

mapfile -t demo_login_urls < <(
  START_PAYLOAD="${start_payload}" BASE_URL="${BASE_URL}" "${PYTHON_BIN}" - <<'PY'
import json
import os

payload = json.loads(os.environ["START_PAYLOAD"])
for url in payload["urls"]:
    print(url if url.startswith("http") else os.environ.get("BASE_URL", "http://localhost:5000") + url)
PY
)

if [[ "${#demo_login_urls[@]}" -ne 3 ]]; then
  echo "Expected 3 demo login URLs but received ${#demo_login_urls[@]}."
  exit 1
fi

echo "Opening demo tabs..."
for url in "${demo_login_urls[@]}"; do
  open_url "${url}"
  sleep 1
done

echo "Demo ready."
echo "Password: ${DEMO_PASSWORD:-demo12345}"
echo "Matching report saved to demo_matching.json"
echo "Flask server log: ${LOG_FILE}"
echo "Press Ctrl+C to stop the server."

wait "${SERVER_PID}"

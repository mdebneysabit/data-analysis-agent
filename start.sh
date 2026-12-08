#!/usr/bin/env bash
# Start the Data Analysis Agent and open it in your default browser (Chrome, Safari, Firefox, Edge...).
#
#   ./start.sh            this computer only: http://localhost:8000
#   ./start.sh --lan      also reachable from phones and laptops on the same Wi-Fi (see the warning it prints)
#   PORT=8080 ./start.sh  another port
#
# Press Ctrl+C in this window to stop it.
set -euo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-8000}"
HOST=127.0.0.1

if [ "${1:-}" = "--lan" ]; then
  HOST=0.0.0.0
  IP=$( (ipconfig getifaddr en0 || ipconfig getifaddr en1 || hostname -I | awk '{print $1}') 2>/dev/null || true)
  echo "WARNING: anyone on this network can open the app at http://${IP:-your-computer-IP}:${PORT}"
  echo "         and pick any demo user. There is no real sign-in yet, so use this on a trusted network only."
fi

if [ ! -x .venv/bin/python ]; then
  echo "First run: installing Python packages (a minute or two)..."
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi

cd backend
# Seed the demo warehouse the first time (an embedded PostgreSQL, unless DATABASE_URL points elsewhere).
if ! ../.venv/bin/python -c "
from app.db import reader_connect
with reader_connect() as c: c.execute('SELECT 1 FROM sales.orders LIMIT 1')
" >/dev/null 2>&1; then
  echo "First run: creating the demo warehouse..."
  ../.venv/bin/python -m seed.seed
fi

# Use the real Claude agent when it has been set up and a sign-in or key is present; otherwise the free offline demo.
if [ -z "${AGENT_MODE:-}" ]; then
  if [ -f agent/agent_ids.json ] && { [ -n "${ANTHROPIC_API_KEY:-}" ] || command -v ant >/dev/null 2>&1; }; then
    AGENT_MODE=managed
  else
    AGENT_MODE=offline
  fi
fi
export AGENT_MODE
echo "Mode: $AGENT_MODE   (AGENT_MODE=managed ./start.sh to force the Claude agent)"

URL="http://localhost:${PORT}"
(
  for _ in $(seq 1 40); do
    if curl -fs "$URL/api/health" >/dev/null 2>&1; then break; fi
    sleep 0.5
  done
  if command -v open >/dev/null 2>&1; then open "$URL"; elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL"; fi
) &
echo "Opening $URL in your browser..."
exec ../.venv/bin/uvicorn app.main:app --host "$HOST" --port "$PORT"

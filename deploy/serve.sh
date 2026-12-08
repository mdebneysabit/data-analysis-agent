#!/usr/bin/env sh
# Container start: create the demo warehouse if this disk doesn't have it yet (about 2 seconds), then serve.
set -eu
cd "$(dirname "$0")/../backend"
if ! python -c "
from app.db import reader_connect
with reader_connect() as c: c.execute('SELECT 1 FROM sales.orders LIMIT 1')
" >/dev/null 2>&1; then
  echo "Creating the demo warehouse..."
  python -m seed.seed
fi
echo "Mode: ${AGENT_MODE:-managed}"
exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips='*'

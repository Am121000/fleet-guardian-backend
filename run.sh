#!/usr/bin/env bash
# Fleet Guardian AI launcher.
#   ./run.sh            wait for data: the simulator POSTs to /api/ingest (default, local testing)
#   ./run.sh sim        built-in demo generator (no simulator app needed; also used by the scale test)
#   ./run.sh kafka      consume the Condense Kafka topic (reads .env)
#   ./run.sh check      verify Kafka connectivity (reads .env)
#   ./run.sh test       run the test suite
# Optional: PORT=9000 ./run.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
BACKEND="$ROOT"
PORT="${PORT:-8080}"
MODE="${1:-http}"

if [ ! -x "$BACKEND/.venv/bin/python" ]; then
  echo "Creating virtualenv..."
  python3 -m venv "$BACKEND/.venv"
fi
PY="$BACKEND/.venv/bin/python"

# Install/refresh dependencies whenever the requirements files change (or the last install failed).
STAMP="$BACKEND/.venv/.requirements.sha"
WANT="$("$PY" -c 'import hashlib,sys; print(hashlib.sha1(b"".join(open(f,"rb").read() for f in sys.argv[1:])).hexdigest())' "$ROOT/requirements.txt" "$ROOT/requirements-dev.txt")"
if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$WANT" ]; then
  echo "Installing dependencies (slow networks: this retries; Ctrl-C and re-run is safe)..."
  # Only mark as installed after pip succeeds, so an interrupted install is retried next run.
  "$PY" -m pip install --disable-pip-version-check --default-timeout 60 --retries 8 \
    -r "$ROOT/requirements-dev.txt"
  echo "$WANT" > "$STAMP"
fi

load_env() {
  if [ -f "$ROOT/.env" ]; then
    set -a; . "$ROOT/.env"; set +a
  else
    echo "No .env found. Run: cp .env.example .env and fill in the KAFKA_* values." >&2
    exit 1
  fi
}

cd "$BACKEND"

# If the port is taken (e.g. an old server is still running), use the next free one.
free_port() {
  "$PY" - "$1" <<'PYEOF'
import socket, sys
p = int(sys.argv[1])
for port in range(p, p + 20):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # same behaviour as uvicorn: ignore sockets still closing
    try:
        s.bind(("127.0.0.1", port)); s.close(); print(port); break
    except OSError:
        s.close()
else:
    print(p)
PYEOF
}
case "$MODE" in http|sim|kafka)
  WANTED="$PORT"; PORT="$(free_port "$PORT")"
  [ "$PORT" != "$WANTED" ] && echo "Port $WANTED is busy, using $PORT instead."
  ;;
esac

case "$MODE" in
  http)
    export SOURCE=http
    echo "Fleet Guardian backend (waiting for the simulator to POST /api/ingest) -> http://localhost:$PORT"
    exec "$PY" -m uvicorn app.main:app --port "$PORT"
    ;;
  sim)
    export SOURCE=sim
    echo "Fleet Guardian (simulator) -> http://localhost:$PORT"
    exec "$PY" -m uvicorn app.main:app --port "$PORT"
    ;;
  kafka)
    load_env
    export SOURCE=kafka
    echo "Fleet Guardian (Kafka: ${KAFKA_TOPIC:-?}) -> http://localhost:$PORT"
    exec "$PY" -m uvicorn app.main:app --port "$PORT"
    ;;
  check)
    load_env
    exec "$PY" scripts/check_kafka.py
    ;;
  test)
    exec "$PY" -m pytest -q tests
    ;;
  *)
    echo "Usage: $0 [http|sim|kafka|check|test]" >&2
    exit 2
    ;;
esac

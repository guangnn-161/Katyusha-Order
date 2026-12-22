#!/usr/bin/env bash
# Katyusha Order launcher for macOS / Linux.
set -euo pipefail
cd "$(dirname "$0")"

MODE="prod"
REBUILD=0
for arg in "$@"; do
  case "$arg" in
    --dev) MODE="dev" ;;
    --rebuild) REBUILD=1 ;;
    --help|-h)
      echo "Usage: ./run.sh [--dev] [--rebuild]"
      exit 0
      ;;
  esac
done

if [ -f ".env" ]; then
  set -a
  # shellcheck disable=SC1091
  source ".env"
  set +a
fi

ACE_HOST="${ACE_HOST:-127.0.0.1}"
ACE_PORT="${ACE_PORT:-8766}"

VENV_DIR="$(pwd)/.venv"
if [ ! -e "$VENV_DIR" ]; then
  echo "[setup] Creating local Python virtual environment (.venv)..."
  if command -v uv >/dev/null 2>&1; then
    uv venv "$VENV_DIR"
  elif command -v python3 >/dev/null 2>&1; then
    python3 -m venv "$VENV_DIR"
  else
    echo "[error] Python 3.11+ or uv was not found." >&2
    exit 1
  fi
fi

VPY="$VENV_DIR/bin/python"
if [ ! -x "$VPY" ]; then
  VPY="$VENV_DIR/Scripts/python.exe"
fi

echo "[setup] Installing Python dependencies..."
if command -v uv >/dev/null 2>&1; then
  uv pip install --python "$VPY" -r backend/requirements.txt
else
  "$VPY" -m pip install -r backend/requirements.txt
fi

mkdir -p data
echo "[setup] Running database migrations..."
"$VPY" -m alembic upgrade head

if ! command -v npm >/dev/null 2>&1; then
  echo "[error] npm was not found. Install Node.js 18+ and run again." >&2
  exit 1
fi
if [ ! -d frontend/node_modules ] || ! cmp -s frontend/package.json frontend/node_modules/.ace_pkg.lock 2>/dev/null; then
  echo "[setup] Installing frontend dependencies..."
  ( cd frontend && npm install )
  cp frontend/package.json frontend/node_modules/.ace_pkg.lock 2>/dev/null || true
fi

if [ "$MODE" = "prod" ]; then
  if [ "$REBUILD" -eq 1 ] || [ ! -f frontend/dist/index.html ]; then
    echo "[build] Building frontend production bundle..."
    ( cd frontend && npm run build )
  fi
  echo "[run] Starting server on http://${ACE_HOST}:${ACE_PORT}"
  ( sleep 3; (open "http://${ACE_HOST}:${ACE_PORT}" 2>/dev/null || xdg-open "http://${ACE_HOST}:${ACE_PORT}" 2>/dev/null) >/dev/null 2>&1 ) &
  exec "$VPY" -m uvicorn app.main:app --app-dir backend --host "$ACE_HOST" --port "$ACE_PORT"
fi

BACK_LOG="${TMPDIR:-/tmp}/katyusha-backend-$$.log"
"$VPY" -m uvicorn app.main:app --app-dir backend --host "$ACE_HOST" --port "$ACE_PORT" --reload > >(tee "$BACK_LOG") 2>&1 &
BACK_PID=$!
cleanup() { kill "$BACK_PID" >/dev/null 2>&1 || true; }
trap cleanup INT TERM EXIT

for _ in $(seq 1 90); do
  if ! kill -0 "$BACK_PID" >/dev/null 2>&1; then
    tail -n 60 "$BACK_LOG" 2>/dev/null || true
    exit 1
  fi
  if curl -sf -o /dev/null "http://${ACE_HOST}:${ACE_PORT}/api/healthz" 2>/dev/null; then
    break
  fi
  sleep 0.8
done

( sleep 4; (open "http://localhost:5173" 2>/dev/null || xdg-open "http://localhost:5173" 2>/dev/null) >/dev/null 2>&1 ) &
( cd frontend && exec npm run dev )

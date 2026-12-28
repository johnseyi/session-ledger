#!/usr/bin/env bash
# Start Session Ledger.
#   scripts/start.sh live      -> reads your MT5 terminal's mailbox.   http://127.0.0.1:8787/
#   scripts/start.sh fixture   -> SYNTHETIC data only (no MT5 needed). http://127.0.0.1:8788/
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MODE="${1:-live}"
case "$MODE" in live) PORT=8787 ;; fixture) PORT=8788 ;; *) echo "usage: $0 live|fixture"; exit 2 ;; esac

"$ROOT/scripts/db.sh" start

if [ ! -x "$ROOT/backend/.venv/bin/python" ]; then
  echo "[setup] creating Python venv"
  "${PYTHON:-python3.12}" -m venv "$ROOT/backend/.venv"
  "$ROOT/backend/.venv/bin/pip" install -q -r "$ROOT/backend/requirements.txt"
fi
if [ ! -d "$ROOT/frontend/node_modules" ]; then (cd "$ROOT/frontend" && pnpm install --frozen-lockfile); fi
if [ ! -f "$ROOT/frontend/dist/index.html" ] || [ -n "$(find "$ROOT/frontend/src" "$ROOT/frontend/index.html" -newer "$ROOT/frontend/dist/index.html" 2>/dev/null | head -1)" ]; then
  echo "[setup] building frontend"; (cd "$ROOT/frontend" && pnpm run build >/dev/null)
fi

mkdir -p "$ROOT/.run"
PUB_PID=""
cleanup() { [ -n "$PUB_PID" ] && kill "$PUB_PID" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

if [ "$MODE" = fixture ] && [ -z "${SL_NO_PUBLISHER:-}" ]; then
  rm -rf "$ROOT/.run/fixture-mailbox"
  "$ROOT/scripts/fixture.sh" steady >"$ROOT/.run/fixture-publisher.log" 2>&1 &
  PUB_PID=$!
  echo "[fixture] steady synthetic publisher started (pid $PUB_PID). Inject faults with scripts/fixture.sh <scenario>"
fi

cd "$ROOT/backend"
exec .venv/bin/python -m sessionledger --mode "$MODE" --port "$PORT"

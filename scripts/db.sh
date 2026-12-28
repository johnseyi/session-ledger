#!/usr/bin/env bash
# Project-local PostgreSQL 17 cluster. Unix-socket only (no TCP), isolated from any other cluster.
# usage: scripts/db.sh start|stop|status|psql [dbname]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PGBIN="${PGBIN:-/opt/homebrew/opt/postgresql@17/bin}"
DATA="$ROOT/.data/pg"
SOCK="$ROOT/.data/pgsock"
PORT="${SL_PGPORT:-55433}"

ensure() {
  mkdir -p "$SOCK"
  if [ ! -f "$DATA/PG_VERSION" ]; then
    echo "[db] initialising cluster in $DATA"
    "$PGBIN/initdb" -D "$DATA" -U sessionledger --auth=trust -E UTF8 --locale=C >/dev/null
  fi
}
running() { "$PGBIN/pg_ctl" -D "$DATA" status >/dev/null 2>&1; }
case "${1:-}" in
  start)
    ensure
    if ! running; then
      "$PGBIN/pg_ctl" -D "$DATA" -l "$ROOT/.data/pg.log" -w \
        -o "-p $PORT -k $SOCK -c listen_addresses='' -c shared_buffers=64MB -c max_connections=20" start >/dev/null
    fi
    for db in session_ledger session_ledger_fixture; do
      "$PGBIN/psql" -h "$SOCK" -p "$PORT" -U sessionledger -d postgres -tAc \
        "SELECT 1 FROM pg_database WHERE datname='$db'" | grep -q 1 || \
        "$PGBIN/createdb" -h "$SOCK" -p "$PORT" -U sessionledger "$db"
    done
    echo "[db] up: socket=$SOCK port=$PORT"
    ;;
  stop) running && "$PGBIN/pg_ctl" -D "$DATA" -m fast stop || echo "[db] not running" ;;
  status) running && echo "running" || echo "stopped" ;;
  psql) shift; exec "$PGBIN/psql" -h "$SOCK" -p "$PORT" -U sessionledger -d "${1:-session_ledger}" ;;
  *) echo "usage: $0 start|stop|status|psql [db]"; exit 2 ;;
esac

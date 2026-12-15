#!/bin/sh
set -eu

usage() {
  cat <<'EOF'
Mi Health Link Container Entrypoint

Usage:
  docker run ... ghcr.io/alotofganlan/mi-health-link:<tag> <command> [args...]

Commands:
  mcp               Run Streamable HTTP MCP server (default, listens on MCP_HOST:MCP_PORT)
  stdio             Run local MCP server over stdio (use with `docker run -i`)
  login             Sign in to Xiaomi Account (QR scan by default; --password for password login)
  devices           Show bound Xiaomi wearables & dynamically detected hardware capabilities
  discover          Run initial health-metric discovery & history backfill
  auto-sync         Run a single incremental health/workout/diet sync
  sync-loop         Run periodic incremental sync daemon (SYNC_INTERVAL_SECONDS, default 900)
  init-db           Apply standalone PostgreSQL bootstrap schema idempotently
  migrate-postgres  Read-only migration from Supabase to PostgreSQL
  show-config       Print redacted runtime configuration
  help              Show this message
EOF
}

run_sync_loop() {
  INTERVAL="${SYNC_INTERVAL_SECONDS:-900}"
  WINDOW_HOURS="${SYNC_RECENT_WINDOW_HOURS:-24}"
  CREDS_FILE="${XIAOMI_CREDENTIALS_FILE:-/data/xiaomi-credentials.json}"
  HEARTBEAT_FILE="/tmp/sync-heartbeat"

  case "$INTERVAL" in
    ''|*[!0-9]*)
      echo "[sync-loop] invalid SYNC_INTERVAL_SECONDS='$INTERVAL'; defaulting to 900" >&2
      INTERVAL=900
      ;;
  esac
  if [ "$INTERVAL" -lt 60 ]; then
    INTERVAL=60
  fi

  STOP=0
  handle_signal() {
    STOP=1
    if [ -n "${SLEEP_PID:-}" ]; then
      kill "$SLEEP_PID" 2>/dev/null || true
    fi
  }
  trap handle_signal INT TERM

  echo "[sync-loop] started (interval=${INTERVAL}s, window=${WINDOW_HOURS}h)" >&2
  date -u +"%Y-%m-%dT%H:%M:%SZ" > "$HEARTBEAT_FILE"

  while [ "$STOP" -eq 0 ]; do
    if [ ! -s "$CREDS_FILE" ]; then
      echo "[sync-loop] waiting for Xiaomi credentials at $CREDS_FILE (run: docker compose run --rm mcp login)" >&2
      date -u +"%Y-%m-%dT%H:%M:%SZ" > "$HEARTBEAT_FILE"
    else
      echo "[sync-loop] running incremental sync..." >&2
      if mi-health-link-auto-sync --recent-window-hours "$WINDOW_HOURS" "$@"; then
        echo "[sync-loop] sync completed" >&2
      else
        rc=$?
        echo "[sync-loop] sync exited with status $rc; will retry next cycle" >&2
      fi
      date -u +"%Y-%m-%dT%H:%M:%SZ" > "$HEARTBEAT_FILE"
    fi

    if [ "$STOP" -ne 0 ]; then
      break
    fi
    sleep "$INTERVAL" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || true
    SLEEP_PID=""
  done

  echo "[sync-loop] received shutdown signal; exiting cleanly" >&2
  exit 0
}

CMD="${1:-mcp}"
if [ "$#" -gt 0 ]; then
  shift
fi

case "$CMD" in
  mcp)
    exec mi-health-link-mcp --transport http "$@"
    ;;
  stdio)
    exec mi-health-link-mcp --transport stdio "$@"
    ;;
  login)
    exec mi-health-link login "$@"
    ;;
  devices)
    exec mi-health-link devices "$@"
    ;;
  discover)
    exec mi-health-link discover "$@"
    ;;
  init-db)
    exec mi-health-link init-db "$@"
    ;;
  migrate-postgres)
    exec mi-health-link migrate-postgres "$@"
    ;;
  show-config)
    exec mi-health-link show-config "$@"
    ;;
  auto-sync)
    exec mi-health-link-auto-sync "$@"
    ;;
  sync-loop)
    run_sync_loop "$@"
    ;;
  help|-h|--help)
    usage
    exit 0
    ;;
  *)
    exec "$CMD" "$@"
    ;;
esac

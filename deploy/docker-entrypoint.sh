#!/bin/sh
set -eu

if command -v python >/dev/null 2>&1; then
  PYTHON_BIN="python"
else
  PYTHON_BIN="python3"
fi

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
  sync-health       Validate sync-loop health status (used by Docker HEALTHCHECK)
  mcp-health        Validate MCP HTTP /health endpoint (used by Docker HEALTHCHECK)
  init-db           Apply standalone PostgreSQL bootstrap schema idempotently
  migrate-postgres  Read-only migration from Supabase to PostgreSQL
  show-config       Print redacted runtime configuration
  help              Show this message
EOF
}

parse_positive_int() {
  raw="$1"
  default_val="$2"
  min_val="$3"
  label="$4"
  case "$raw" in
    ''|*[!0-9]*)
      echo "[sync-loop] invalid ${label}='${raw}'; defaulting to ${default_val}" >&2
      printf '%s\n' "$default_val"
      return 0
      ;;
  esac
  if [ "$raw" -lt "$min_val" ]; then
    printf '%s\n' "$min_val"
    return 0
  fi
  printf '%s\n' "$raw"
}

write_sync_health() {
  HEALTH_FILE="$1" \
  HEALTH_PID="$2" \
  HEALTH_STATUS="$3" \
  HEALTH_REASON="$4" \
  HEALTH_IN_PROGRESS="$5" \
  HEALTH_STARTED_AT="$6" \
  HEALTH_LAST_RUN_STARTED_AT="$7" \
  HEALTH_LAST_RUN_FINISHED_AT="$8" \
  HEALTH_LAST_SUCCESS_AT="$9" \
  HEALTH_LAST_ERROR_AT="${10}" \
  HEALTH_LAST_EXIT_CODE="${11}" \
  HEALTH_CONSECUTIVE_FAILURES="${12}" \
  HEALTH_INTERVAL="${13}" \
  HEALTH_RUN_TIMEOUT="${14}" \
  HEALTH_MAX_FAILURES="${15}" \
  "$PYTHON_BIN" -c '
import json, os, time

def opt_float(name):
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else None

def opt_int(name):
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else None

path = os.environ["HEALTH_FILE"]
payload = {
    "pid": int(os.environ["HEALTH_PID"]),
    "status": os.environ["HEALTH_STATUS"],
    "reason": os.environ["HEALTH_REASON"],
    "in_progress": os.environ["HEALTH_IN_PROGRESS"] == "1",
    "started_at": float(os.environ["HEALTH_STARTED_AT"]),
    "updated_at": time.time(),
    "last_run_started_at": opt_float("HEALTH_LAST_RUN_STARTED_AT"),
    "last_run_finished_at": opt_float("HEALTH_LAST_RUN_FINISHED_AT"),
    "last_success_at": opt_float("HEALTH_LAST_SUCCESS_AT"),
    "last_error_at": opt_float("HEALTH_LAST_ERROR_AT"),
    "last_exit_code": opt_int("HEALTH_LAST_EXIT_CODE"),
    "consecutive_failures": int(os.environ["HEALTH_CONSECUTIVE_FAILURES"]),
    "interval_seconds": int(os.environ["HEALTH_INTERVAL"]),
    "run_timeout_seconds": int(os.environ["HEALTH_RUN_TIMEOUT"]),
    "max_consecutive_failures": int(os.environ["HEALTH_MAX_FAILURES"]),
}
tmp_path = f"{path}.tmp.{os.getpid()}"
with open(tmp_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, sort_keys=True)
    fh.flush()
    os.fsync(fh.fileno())
os.replace(tmp_path, path)
'
}

run_with_timeout() {
  timeout_sec="$1"
  shift
  SYNC_CHILD_TIMEOUT="$timeout_sec" "$PYTHON_BIN" -c '
import os, signal, subprocess, sys

timeout_sec = int(os.environ["SYNC_CHILD_TIMEOUT"])
cmd = sys.argv[1:]
proc = subprocess.Popen(cmd)

def _forward_signal(signum, _frame):
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
    sys.exit(128 + signum)

signal.signal(signal.SIGTERM, _forward_signal)
signal.signal(signal.SIGINT, _forward_signal)

try:
    rc = proc.wait(timeout=timeout_sec)
except subprocess.TimeoutExpired:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    sys.exit(124)
sys.exit(rc)
' "$@"
}

run_sync_health() {
  HEALTH_FILE="${SYNC_HEALTH_FILE:-/tmp/sync-health.json}" \
  "$PYTHON_BIN" -c '
import json, os, sys, time

path = os.environ["HEALTH_FILE"]
if not os.path.isfile(path):
    print(f"sync unhealthy: health file missing ({path})", file=sys.stderr)
    sys.exit(1)

try:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
except Exception as exc:
    print(f"sync unhealthy: unreadable health file ({type(exc).__name__})", file=sys.stderr)
    sys.exit(1)

if not isinstance(data, dict):
    print("sync unhealthy: invalid health payload", file=sys.stderr)
    sys.exit(1)

pid = data.get("pid")
if type(pid) is not int or pid <= 0:
    print("sync unhealthy: invalid sync-loop pid", file=sys.stderr)
    sys.exit(1)

try:
    os.kill(pid, 0)
except ProcessLookupError:
    print(f"sync unhealthy: sync-loop pid {pid} is not running", file=sys.stderr)
    sys.exit(1)
except PermissionError:
    pass

status = data.get("status")
allow_waiting = (os.environ.get("SYNC_HEALTH_ALLOW_WAITING_CREDENTIALS") or "").strip().lower() in {
    "1", "true", "yes", "on",
}
if status == "waiting_credentials":
    if not allow_waiting:
        print("sync unhealthy: waiting for Xiaomi credentials", file=sys.stderr)
        sys.exit(1)
elif status != "ok":
    reason = data.get("reason") or "unknown"
    exit_code = data.get("last_exit_code")
    failures = data.get("consecutive_failures")
    print(
        f"sync unhealthy: status={status} reason={reason} exit_code={exit_code} consecutive_failures={failures}",
        file=sys.stderr,
    )
    sys.exit(1)

consecutive_failures = data.get("consecutive_failures")
max_failures_env = (os.environ.get("SYNC_HEALTH_MAX_CONSECUTIVE_FAILURES") or "").strip()
if max_failures_env:
    try:
        max_failures = max(1, int(max_failures_env))
    except ValueError:
        max_failures = 1
else:
    raw_max = data.get("max_consecutive_failures", 1)
    max_failures = raw_max if type(raw_max) is int and raw_max >= 1 else 1

if type(consecutive_failures) is not int or consecutive_failures < 0 or consecutive_failures >= max_failures:
    print(
        f"sync unhealthy: consecutive_failures={consecutive_failures} limit={max_failures}",
        file=sys.stderr,
    )
    sys.exit(1)

last_exit_code = data.get("last_exit_code")
if status == "waiting_credentials":
    if type(last_exit_code) is not int or last_exit_code != 0:
        print(f"sync unhealthy: last_exit_code={last_exit_code}", file=sys.stderr)
        sys.exit(1)
elif consecutive_failures == 0 and (type(last_exit_code) is not int or last_exit_code != 0):
    print(f"sync unhealthy: last_exit_code={last_exit_code}", file=sys.stderr)
    sys.exit(1)

now = time.time()
updated_at = data.get("updated_at")
if not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool):
    print("sync unhealthy: missing updated_at", file=sys.stderr)
    sys.exit(1)

interval_seconds = data.get("interval_seconds", 900)
if type(interval_seconds) is not int or interval_seconds < 1:
    interval_seconds = 900

run_timeout_seconds = data.get("run_timeout_seconds", max(interval_seconds, 600))
if type(run_timeout_seconds) is not int or run_timeout_seconds < 1:
    run_timeout_seconds = max(interval_seconds, 600)

max_age_env = (os.environ.get("SYNC_HEALTH_MAX_AGE_SECONDS") or "").strip()
if max_age_env:
    try:
        max_age = max(1, int(max_age_env))
    except ValueError:
        max_age = max(interval_seconds * 2 + 120, 300)
else:
    max_age = max(interval_seconds * 2 + 120, 300)

age = now - float(updated_at)
if age > max_age or age < -60:
    print(f"sync unhealthy: stale heartbeat age={age:.1f}s max={max_age}s", file=sys.stderr)
    sys.exit(1)

if status == "ok":
    last_success_at = data.get("last_success_at")
    if not isinstance(last_success_at, (int, float)) or isinstance(last_success_at, bool):
        print("sync unhealthy: missing last_success_at", file=sys.stderr)
        sys.exit(1)
    success_age = now - float(last_success_at)
    if success_age > max_age + run_timeout_seconds:
        print(
            f"sync unhealthy: last success too old ({success_age:.1f}s)",
            file=sys.stderr,
        )
        sys.exit(1)

if data.get("in_progress") is True:
    last_run_started_at = data.get("last_run_started_at")
    if isinstance(last_run_started_at, (int, float)) and not isinstance(last_run_started_at, bool):
        run_elapsed = now - float(last_run_started_at)
        if run_elapsed > run_timeout_seconds + 60:
            print(
                f"sync unhealthy: active sync stalled ({run_elapsed:.1f}s > {run_timeout_seconds}s)",
                file=sys.stderr,
            )
            sys.exit(1)

sys.exit(0)
'
}

run_mcp_health() {
  "$PYTHON_BIN" -c '
import json, os, sys, urllib.request

port = (os.getenv("MCP_PORT") or "8765").strip() or "8765"
url = f"http://127.0.0.1:{port}/health"
try:
    with urllib.request.urlopen(url, timeout=3) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        body_status = body.get("status") if isinstance(body, dict) else None
        if resp.status == 200 and body_status == "ok":
            sys.exit(0)
        print(f"mcp unhealthy: status={resp.status} body_status={body_status}", file=sys.stderr)
        sys.exit(1)
except Exception as exc:
    print(f"mcp unhealthy: {type(exc).__name__}", file=sys.stderr)
    sys.exit(1)
'
}

run_sync_loop() {
  INTERVAL="$(parse_positive_int "${SYNC_INTERVAL_SECONDS:-900}" 900 60 SYNC_INTERVAL_SECONDS)"
  WINDOW_HOURS="$(parse_positive_int "${SYNC_RECENT_WINDOW_HOURS:-24}" 24 1 SYNC_RECENT_WINDOW_HOURS)"
  MAX_FAILURES="$(parse_positive_int "${SYNC_HEALTH_MAX_CONSECUTIVE_FAILURES:-1}" 1 1 SYNC_HEALTH_MAX_CONSECUTIVE_FAILURES)"
  DEFAULT_RUN_TIMEOUT="$INTERVAL"
  if [ "$DEFAULT_RUN_TIMEOUT" -lt 600 ]; then
    DEFAULT_RUN_TIMEOUT=600
  fi
  if [ "$DEFAULT_RUN_TIMEOUT" -gt 1800 ]; then
    DEFAULT_RUN_TIMEOUT=1800
  fi
  RUN_TIMEOUT="$(parse_positive_int "${SYNC_RUN_TIMEOUT_SECONDS:-$DEFAULT_RUN_TIMEOUT}" "$DEFAULT_RUN_TIMEOUT" 30 SYNC_RUN_TIMEOUT_SECONDS)"
  CREDS_FILE="${XIAOMI_CREDENTIALS_FILE:-/data/xiaomi-credentials.json}"
  HEALTH_FILE="${SYNC_HEALTH_FILE:-/tmp/sync-health.json}"

  STARTED_AT="$("$PYTHON_BIN" -c 'import time; print(f"{time.time():.3f}")')"
  LAST_RUN_STARTED_AT=""
  LAST_RUN_FINISHED_AT=""
  LAST_SUCCESS_AT=""
  LAST_ERROR_AT=""
  LAST_EXIT_CODE=""
  CONSECUTIVE_FAILURES=0
  CURRENT_STATUS="starting"
  CURRENT_REASON="booting"
  CHILD_PID=""
  SLEEP_PID=""

  STOP=0
  handle_signal() {
    STOP=1
    if [ -n "${CHILD_PID:-}" ]; then
      kill -TERM "$CHILD_PID" 2>/dev/null || true
    fi
    if [ -n "${SLEEP_PID:-}" ]; then
      kill "$SLEEP_PID" 2>/dev/null || true
    fi
  }
  trap handle_signal INT TERM

  write_sync_health "$HEALTH_FILE" "$$" "$CURRENT_STATUS" "$CURRENT_REASON" "0" \
    "$STARTED_AT" "$LAST_RUN_STARTED_AT" "$LAST_RUN_FINISHED_AT" "$LAST_SUCCESS_AT" \
    "$LAST_ERROR_AT" "$LAST_EXIT_CODE" "$CONSECUTIVE_FAILURES" "$INTERVAL" "$RUN_TIMEOUT" "$MAX_FAILURES"

  echo "[sync-loop] started (interval=${INTERVAL}s, window=${WINDOW_HOURS}h, timeout=${RUN_TIMEOUT}s, max_failures=${MAX_FAILURES})" >&2

  if mi-health-link show-config >/dev/null 2>&1; then
    :
  else
    preflight_rc=$?
    LAST_ERROR_AT="$("$PYTHON_BIN" -c 'import time; print(f"{time.time():.3f}")')"
    CONSECUTIVE_FAILURES=1
    CURRENT_STATUS="failed"
    CURRENT_REASON="preflight_failed"
    LAST_EXIT_CODE="$preflight_rc"
    write_sync_health "$HEALTH_FILE" "$$" "$CURRENT_STATUS" "$CURRENT_REASON" "0" \
      "$STARTED_AT" "$LAST_RUN_STARTED_AT" "$LAST_ERROR_AT" "$LAST_SUCCESS_AT" \
      "$LAST_ERROR_AT" "$LAST_EXIT_CODE" "$CONSECUTIVE_FAILURES" "$INTERVAL" "$RUN_TIMEOUT" "$MAX_FAILURES"
    echo "[sync-loop] startup preflight failed (exit=$preflight_rc)" >&2
    exit "$preflight_rc"
  fi

  while [ "$STOP" -eq 0 ]; do
    if [ ! -s "$CREDS_FILE" ]; then
      echo "[sync-loop] waiting for Xiaomi credentials at $CREDS_FILE (run: docker compose run --rm mcp login)" >&2
      CURRENT_STATUS="waiting_credentials"
      CURRENT_REASON="missing_credentials"
      LAST_EXIT_CODE="0"
      write_sync_health "$HEALTH_FILE" "$$" "$CURRENT_STATUS" "$CURRENT_REASON" "0" \
        "$STARTED_AT" "$LAST_RUN_STARTED_AT" "$LAST_RUN_FINISHED_AT" "$LAST_SUCCESS_AT" \
        "$LAST_ERROR_AT" "$LAST_EXIT_CODE" "$CONSECUTIVE_FAILURES" "$INTERVAL" "$RUN_TIMEOUT" "$MAX_FAILURES"
    else
      LAST_RUN_STARTED_AT="$("$PYTHON_BIN" -c 'import time; print(f"{time.time():.3f}")')"
      write_sync_health "$HEALTH_FILE" "$$" "$CURRENT_STATUS" "$CURRENT_REASON" "1" \
        "$STARTED_AT" "$LAST_RUN_STARTED_AT" "$LAST_RUN_FINISHED_AT" "$LAST_SUCCESS_AT" \
        "$LAST_ERROR_AT" "$LAST_EXIT_CODE" "$CONSECUTIVE_FAILURES" "$INTERVAL" "$RUN_TIMEOUT" "$MAX_FAILURES"

      echo "[sync-loop] running incremental sync..." >&2
      run_with_timeout "$RUN_TIMEOUT" mi-health-link-auto-sync --recent-window-hours "$WINDOW_HOURS" "$@" &
      CHILD_PID=$!
      set +e
      wait "$CHILD_PID"
      rc=$?
      set -e
      CHILD_PID=""

      if [ "$STOP" -ne 0 ]; then
        break
      fi

      LAST_RUN_FINISHED_AT="$("$PYTHON_BIN" -c 'import time; print(f"{time.time():.3f}")')"
      LAST_EXIT_CODE="$rc"
      if [ "$rc" -eq 0 ]; then
        CONSECUTIVE_FAILURES=0
        LAST_SUCCESS_AT="$LAST_RUN_FINISHED_AT"
        CURRENT_STATUS="ok"
        CURRENT_REASON="sync_succeeded"
        echo "[sync-loop] sync completed" >&2
      else
        CONSECUTIVE_FAILURES=$((CONSECUTIVE_FAILURES + 1))
        LAST_ERROR_AT="$LAST_RUN_FINISHED_AT"
        if [ "$rc" -eq 124 ]; then
          CURRENT_REASON="sync_timeout"
        else
          CURRENT_REASON="sync_failed"
        fi
        if [ "$CONSECUTIVE_FAILURES" -ge "$MAX_FAILURES" ] || [ -z "$LAST_SUCCESS_AT" ]; then
          CURRENT_STATUS="failed"
        fi
        echo "[sync-loop] sync exited with status $rc (consecutive_failures=$CONSECUTIVE_FAILURES); will retry next cycle" >&2
      fi

      write_sync_health "$HEALTH_FILE" "$$" "$CURRENT_STATUS" "$CURRENT_REASON" "0" \
        "$STARTED_AT" "$LAST_RUN_STARTED_AT" "$LAST_RUN_FINISHED_AT" "$LAST_SUCCESS_AT" \
        "$LAST_ERROR_AT" "$LAST_EXIT_CODE" "$CONSECUTIVE_FAILURES" "$INTERVAL" "$RUN_TIMEOUT" "$MAX_FAILURES"
    fi

    if [ "$STOP" -ne 0 ]; then
      break
    fi
    sleep "$INTERVAL" &
    SLEEP_PID=$!
    wait "$SLEEP_PID" 2>/dev/null || true
    SLEEP_PID=""
  done

  write_sync_health "$HEALTH_FILE" "$$" "stopping" "shutdown_signal" "0" \
    "$STARTED_AT" "$LAST_RUN_STARTED_AT" "$LAST_RUN_FINISHED_AT" "$LAST_SUCCESS_AT" \
    "$LAST_ERROR_AT" "$LAST_EXIT_CODE" "$CONSECUTIVE_FAILURES" "$INTERVAL" "$RUN_TIMEOUT" "$MAX_FAILURES"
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
  sync-health)
    run_sync_health "$@"
    ;;
  mcp-health)
    run_mcp_health "$@"
    ;;
  help|-h|--help)
    usage
    exit 0
    ;;
  *)
    exec "$CMD" "$@"
    ;;
esac

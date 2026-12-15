from __future__ import annotations

import argparse
import json
import os
import sys
from zoneinfo import ZoneInfo

import httpx

from .auto_discovery import AutoDiscoveryRunner, DiscoveryError, XiaomiAuthExpiredError
from .config import load_credentials, load_settings
from .cycle_refresh import refresh_cycle_cache
from .diet_sync import DietSyncRunner
from .mcp_health_data import NormalizedHealthReader
from .notifications import XIAOMI_AUTH_EXPIRED_MESSAGE, notify_xiaomi_auth_expired
from .recent_sync import run_recent_sync
from .storage import build_health_reader, build_sync_store
from .temperature_store import TemperatureAwareStore
from .wake_report import check_pending_sleep_report
from .workout_sync import WorkoutSyncRunner
from .xiaomi import XiaomiHealthClient


CYCLE_REFRESH_TEMPERATURE_KEYS = frozenset({
    "temperature_characteristic",
    "temperature_trend",
})


def _should_run_cycle_refresh(
    selected_keys: set[str] | None,
    apk_path: str | None,
    capability_exclusions: tuple[str, ...] | frozenset[str] = (),
) -> bool:
    if not (apk_path or "").strip():
        return False
    if selected_keys is None:
        if "temperature_characteristic" in capability_exclusions:
            return False
        return True
    return bool(selected_keys & CYCLE_REFRESH_TEMPERATURE_KEYS)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mi-health-link-auto-sync")
    parser.add_argument(
        "--recent-window-hours",
        type=int,
        default=24,
        help="How far back to refresh each run (default: 24 hours).",
    )
    parser.add_argument(
        "--latest-limit",
        type=int,
        default=30,
        help="Per-key limit used by Xiaomi's latest fitness endpoint.",
    )
    parser.add_argument(
        "--key",
        action="append",
        dest="selected_keys",
        default=None,
        help="Optional Xiaomi key to sync; repeat for multiple keys.",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    if args.recent_window_hours <= 0:
        print("--recent-window-hours must be positive.", file=sys.stderr)
        return 2
    if args.latest_limit <= 0:
        print("--latest-limit must be positive.", file=sys.stderr)
        return 2

    settings = load_settings()
    try:
        store = build_sync_store(settings, supabase_cls=TemperatureAwareStore)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if store is None:
        print(
            "Storage backend is required for automatic synchronization "
            "(configure DATABASE_URL or Supabase).",
            file=sys.stderr,
        )
        return 2
    creds = load_credentials(settings.credentials_file, settings.region)

    def progress(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    cycle_refresh: dict[str, object] | None = None
    try:
        with XiaomiHealthClient(settings, creds) as client:
            requested = None if args.selected_keys is None else {
                str(key) for key in args.selected_keys if str(key)
            }
            sync_result = run_recent_sync(
                client=client,
                store=store,
                recent_window_seconds=args.recent_window_hours * 60 * 60,
                latest_limit=args.latest_limit,
                selected_keys=requested,
                progress=progress,
                health_runner_class=AutoDiscoveryRunner,
                diet_runner_class=DietSyncRunner,
                workout_runner_class=WorkoutSyncRunner,
            )
            if _should_run_cycle_refresh(
                requested,
                os.getenv("MI_HEALTH_MENSTRUAL_APK"),
                getattr(sync_result, "capability_exclusions", ()),
            ):
                try:
                    reader = build_health_reader(
                        settings,
                        supabase_cls=NormalizedHealthReader,
                    )
                    if reader is None:
                        raise RuntimeError("No health reader configured")
                    tz = ZoneInfo(os.getenv("WAKE_TIMEZONE", "Asia/Shanghai"))
                    cycle_refresh = refresh_cycle_cache(
                        client=client,
                        reader=reader,
                        tz=tz,
                        progress=progress,
                    )
                except Exception as exc:
                    progress(
                        f"[cycle-refresh] non-blocking failure: {type(exc).__name__}"
                    )
                    cycle_refresh = {
                        "status": "failed",
                        "error_type": type(exc).__name__,
                    }
    except XiaomiAuthExpiredError as exc:
        notify_xiaomi_auth_expired(XIAOMI_AUTH_EXPIRED_MESSAGE)
        print(f"Automatic sync failed: {exc}", file=sys.stderr)
        return 1
    except DiscoveryError as exc:
        print(f"Automatic sync failed: {exc}", file=sys.stderr)
        return 1
    except httpx.TransportError as exc:
        print(f"Xiaomi network request failed after retries: {exc}", file=sys.stderr)
        return 1

    sleep_report = None
    if requested is None or "sleep" in requested:
        sleep_report = check_pending_sleep_report()

    health_errors = (
        getattr(sync_result.health, "errors", None)
        if sync_result.health is not None
        else None
    )
    special_errors = getattr(sync_result, "special_errors", None)
    summary_payload: dict[str, object] = {
        "status": "ok",
        "recent_window_hours": args.recent_window_hours,
        "discovered_count": len(sync_result.health.discovered_keys) if sync_result.health is not None else 0,
        "new_keys": sync_result.health.new_keys if sync_result.health is not None else [],
        "diet": sync_result.diet,
        "workout": sync_result.workout,
        "special": getattr(sync_result, "special", None),
        "sleep_report": sleep_report,
        "cycle_refresh": cycle_refresh,
    }
    if health_errors:
        summary_payload["health_errors"] = dict(health_errors)
    if special_errors:
        summary_payload["special_errors"] = dict(special_errors)
    capability_exclusions = getattr(sync_result, "capability_exclusions", ())
    if capability_exclusions:
        summary_payload["capability_exclusions"] = list(capability_exclusions)
    sleep_rhythm_sensors = getattr(sync_result, "sleep_rhythm_sensors", None)
    if sleep_rhythm_sensors is not None:
        summary_payload["sleep_rhythm_sensors"] = sleep_rhythm_sensors
    print(json.dumps(summary_payload, ensure_ascii=False))
    return 0


def main() -> None:
    args = build_parser().parse_args()
    raise SystemExit(run(args))


if __name__ == "__main__":
    main()

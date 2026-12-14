from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time as dt_time, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any
from zoneinfo import ZoneInfo

from .algo_curse import (
    ALGO_CURSE_COMPATIBLE_APK_VERSION,
    DEFAULT_ALGO_CURSE_CACHE_PATH,
    NATIVE_REPLAY_SOURCE,
    SHANGHAI,
    resolve_algo_curse_file_env,
    validate_algo_curse_rows,
    validate_algo_curse_structure,
)
from .config import load_credentials, load_settings
from .cycle_prediction import (
    TEMPERATURE_WINDOW_DAYS,
    _parse_cycles,
    extract_recent_paired_periods,
    local_midnight_epoch,
    normalize_curse_setting,
    predict_xiaomi_cycle,
)
from .mcp_health_data import NormalizedHealthReader
from .storage import build_health_reader
from .xiaomi import XiaomiHealthClient


CYCLE_SETTINGS_NOTE = (
    "周期长度与经期长度由历史经期记录按小米日历规则推算，非 App 手工设置直读。"
)
SHANGHAI_OFFSET_SECONDS = 28800
CURSE_SETTING_DID = "xiaomiwear_app"
CURSE_SETTING_MODULE = "device_setting"
CURSE_SETTING_KEY = "curse"
CURSE_SETTING_LIMIT = 20
CURSE_SETTING_MAX_PAGES = 5
DEFAULT_ESTIMATED_MENSTRUAL_DAYS = 5


def _strict_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return int(value)
    return None


def _sanitize_curse_setting_value(raw_value: Any) -> dict[str, Any] | None:
    """Parse CurseSetting JSON and retain only safe non-PII flags and lengths."""
    if isinstance(raw_value, str):
        try:
            parsed = json.loads(raw_value)
        except json.JSONDecodeError:
            return None
    elif isinstance(raw_value, Mapping):
        parsed = raw_value
    else:
        return None
    if not isinstance(parsed, Mapping):
        return None

    cycle_raw = _strict_int(parsed.get("menstrualCycle"))
    configured_cycle = cycle_raw if cycle_raw is not None and 1 <= cycle_raw <= 120 else None

    period_raw = _strict_int(parsed.get("estimatedMenstrualDays"))
    if period_raw is not None and period_raw <= 0:
        # APK 3.62.0 CurseSetting.getEstimatedMenstrualDays(): if <= 0 returns 5
        configured_period: int | None = DEFAULT_ESTIMATED_MENSTRUAL_DAYS
    elif period_raw is not None and 1 <= period_raw <= 30:
        configured_period = period_raw
    else:
        configured_period = None

    pred_raw = _strict_int(parsed.get("intelligentPrediction"))
    algo_raw = _strict_int(parsed.get("algoIntelligentPrediction"))
    if configured_cycle is None and configured_period is None and pred_raw is None and algo_raw is None:
        return None

    return {
        "available": True,
        "status": "ok",
        "configured_cycle_days": configured_cycle,
        "configured_period_days": configured_period,
        "prediction_enabled": (pred_raw != 0) if pred_raw is not None else None,
        "algo_prediction_enabled": (algo_raw != 0) if algo_raw is not None else None,
    }


def fetch_curse_setting(
    client: Any,
    *,
    max_pages: int = CURSE_SETTING_MAX_PAGES,
) -> dict[str, Any]:
    """Read-only fetch of Xiaomi cloud curse setting, stripping userId and all PII."""
    getter = getattr(client, "get_user_device_settings", None)
    if not callable(getter):
        return {
            "available": False,
            "status": "client_unsupported",
        }

    last_id = 0
    for _ in range(max(1, int(max_pages))):
        try:
            response = getter(
                did=CURSE_SETTING_DID,
                module=CURSE_SETTING_MODULE,
                update_time=0,
                last_id=last_id,
                limit=CURSE_SETTING_LIMIT,
            )
        except Exception as exc:
            return {
                "available": False,
                "status": "fetch_failed",
                "error": type(exc).__name__,
            }

        status_code = getattr(response, "status_code", None)
        if not isinstance(status_code, int) or not (200 <= status_code < 300):
            return {
                "available": False,
                "status": "fetch_failed",
                "error": f"http_{status_code}",
            }

        body = getattr(response, "json_data", None)
        if not isinstance(body, Mapping):
            return {
                "available": False,
                "status": "invalid_response",
                "error": "non_json",
            }
        code = body.get("code")
        if code not in (None, 0):
            return {
                "available": False,
                "status": "fetch_failed",
                "error": f"api_code_{code}",
            }

        result = body.get("result")
        if not isinstance(result, Mapping):
            return {
                "available": False,
                "status": "invalid_response",
                "error": "missing_result",
            }

        datas = result.get("datas")
        if isinstance(datas, list):
            for item in datas:
                if isinstance(item, Mapping) and item.get("key") == CURSE_SETTING_KEY:
                    sanitized = _sanitize_curse_setting_value(item.get("value"))
                    if sanitized is None:
                        return {
                            "available": False,
                            "status": "invalid_curse_payload",
                        }
                    return sanitized

        next_last_id = _strict_int(result.get("last_id"))
        if next_last_id is None or next_last_id == -1 or next_last_id == last_id or not datas:
            break
        last_id = next_last_id

    return {
        "available": False,
        "status": "missing_curse_key",
    }


class CycleRefreshError(RuntimeError):
    """Raised when native cycle replay returns invalid structure or cannot run."""


def resolve_cache_file(cache_file: str | Path | None = None) -> Path:
    if cache_file is not None and str(cache_file).strip():
        return Path(str(cache_file).strip())
    configured = resolve_algo_curse_file_env()
    if configured:
        return Path(configured)
    return DEFAULT_ALGO_CURSE_CACHE_PATH


def _default_fetch_temperature_features(
    client: Any,
    *,
    as_of: int,
    tz_seconds: int = SHANGHAI_OFFSET_SECONDS,
) -> list[bytes]:
    from . import temperature_files

    return temperature_files.fetch_temperature_features(
        client,
        as_of=as_of,
        tz_seconds=tz_seconds,
    )


def _default_replay(
    *,
    features: list[bytes],
    starts: list[int],
    ends: list[int],
    cycle_days: int,
    period_days: int,
    next_start: int,
    next_end: int,
    next_ovulation: int,
    as_of: int,
    tz_seconds: int = SHANGHAI_OFFSET_SECONDS,
) -> list[dict[str, Any]]:
    from . import menstrual_replay

    return menstrual_replay.replay(
        features=features,
        starts=starts,
        ends=ends,
        cycle_days=cycle_days,
        period_days=period_days,
        next_start=next_start,
        next_end=next_end,
        next_ovulation=next_ovulation,
        as_of=as_of,
        tz_seconds=tz_seconds,
    )


def _read_existing_cache_raw(path: Path) -> tuple[bool, Any | None]:
    if not path.exists():
        return False, None
    if not path.is_file():
        raise CycleRefreshError("cache path exists and is not a regular file")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return True, None
    return True, payload


def _ensure_safe_replay_cache_target(path: Path) -> dict[str, Any] | None:
    """Return existing replay cache dict, or refuse to overwrite manual/non-replay files."""
    exists, payload = _read_existing_cache_raw(path)
    if not exists:
        return None
    if isinstance(payload, dict) and payload.get("source") == NATIVE_REPLAY_SOURCE:
        return payload
    raise CycleRefreshError(
        "refusing to overwrite existing non-replay algo_curse file; "
        "use a dedicated replay cache path"
    )


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _latest_menstruation_marker(records: Sequence[Mapping[str, Any]]) -> str | None:
    markers = [
        str(row.get("start_at"))
        for row in records
        if isinstance(row, Mapping) and row.get("start_at")
    ]
    return max(markers) if markers else None


def _is_throttled(
    existing: Mapping[str, Any] | None,
    *,
    generated_day: str,
    latest_temp_char_at: str | None,
    temp_char_count: int,
    latest_menstruation_at: str | None,
    menstruation_count: int,
) -> bool:
    if not isinstance(existing, Mapping):
        return False
    if existing.get("source") != NATIVE_REPLAY_SOURCE:
        return False
    if existing.get("generated_day") != generated_day:
        return False
    if existing.get("latest_temperature_characteristic_at") != latest_temp_char_at:
        return False
    if existing.get("temperature_characteristic_count") != temp_char_count:
        return False
    if existing.get("latest_menstruation_at") != latest_menstruation_at:
        return False
    if existing.get("menstruation_record_count") != menstruation_count:
        return False
    return True


def refresh_cycle_cache(
    *,
    client: Any,
    reader: Any,
    cache_file: str | Path | None = None,
    as_of: int | None = None,
    tz: ZoneInfo = SHANGHAI,
    tz_seconds: int = SHANGHAI_OFFSET_SECONDS,
    force: bool = False,
    fetch_features_fn: Callable[..., list[bytes]] | None = None,
    fetch_curse_setting_fn: Callable[[Any], Mapping[str, Any]] | None = None,
    replay_fn: Callable[..., list[dict[str, Any]]] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Fetch 60-day temperature features, replay Xiaomi native GRU, and atomically cache 3 algo_curse rows."""
    emit = progress or (lambda _msg: None)
    cache_path = resolve_cache_file(cache_file)
    as_of_epoch = int(time.time()) if as_of is None else int(as_of)
    as_of_dt = datetime.fromtimestamp(as_of_epoch, tz=tz)
    as_of_day = as_of_dt.date()

    epoch_start_iso = datetime.combine(date(1970, 1, 1), dt_time.min, tzinfo=tz).isoformat()
    window_start_day = as_of_day - timedelta(days=TEMPERATURE_WINDOW_DAYS - 1)
    window_start_iso = datetime.combine(window_start_day, dt_time.min, tzinfo=tz).isoformat()
    window_end_iso = datetime.combine(as_of_day, dt_time.max, tzinfo=tz).isoformat()

    menstrual_payload = reader.query_all(
        "menstruation",
        start_at=epoch_start_iso,
        end_at=window_end_iso,
    )
    raw_menstrual = (
        menstrual_payload.get("records")
        if isinstance(menstrual_payload, Mapping)
        else []
    )
    menstrual_records = (
        [dict(row) for row in raw_menstrual if isinstance(row, Mapping)]
        if isinstance(raw_menstrual, list)
        else []
    )

    temp_cov = reader.coverage(
        "temperature_characteristic",
        start_at=window_start_iso,
        end_at=window_end_iso,
    )
    latest_temp_char_at = (
        str(temp_cov.get("latest_at"))
        if isinstance(temp_cov, Mapping) and isinstance(temp_cov.get("latest_at"), str)
        else None
    )
    temp_char_count = (
        int(temp_cov.get("count") or 0)
        if isinstance(temp_cov, Mapping)
        else 0
    )
    latest_menstruation_at = _latest_menstruation_marker(menstrual_records)
    existing_cache = _ensure_safe_replay_cache_target(cache_path)

    if not force and _is_throttled(
        existing_cache,
        generated_day=as_of_day.isoformat(),
        latest_temp_char_at=latest_temp_char_at,
        temp_char_count=temp_char_count,
        latest_menstruation_at=latest_menstruation_at,
        menstruation_count=len(menstrual_records),
    ):
        emit("[cycle-refresh] skipped (throttled: same day and latest index unchanged)")
        return {
            "status": "skipped",
            "reason": "throttled_same_day_and_index",
            "source": NATIVE_REPLAY_SOURCE,
            "generated_day": as_of_day.isoformat(),
            "cache_updated": False,
        }

    curse_fetcher = fetch_curse_setting_fn or fetch_curse_setting
    raw_curse_setting = curse_fetcher(client)
    curse_setting = normalize_curse_setting(raw_curse_setting) or {
        "available": False,
        "status": "unavailable",
        "configured_cycle_days": None,
        "configured_period_days": None,
        "prediction_enabled": None,
        "algo_prediction_enabled": None,
    }
    if curse_setting.get("available"):
        emit(
            "[cycle-refresh] loaded cloud curse setting "
            f"(prediction_enabled={curse_setting.get('prediction_enabled')}, "
            f"algo_prediction_enabled={curse_setting.get('algo_prediction_enabled')})"
        )
    else:
        emit(
            "[cycle-refresh] cloud curse setting unavailable "
            f"(status={curse_setting.get('status')}); degrading to history rules"
        )

    baseline = predict_xiaomi_cycle(
        menstrual_records,
        as_of=as_of_day,
        curse_setting=curse_setting,
        timezone=tz,
    )
    if not baseline.get("available"):
        emit("[cycle-refresh] skipped (insufficient menstrual history for baseline)")
        return {
            "status": "skipped",
            "reason": str(baseline.get("reason") or "insufficient_history"),
            "source": NATIVE_REPLAY_SOURCE,
            "generated_day": as_of_day.isoformat(),
            "cloud_setting_available": bool(curse_setting.get("available")),
            "cloud_setting_status": str(curse_setting.get("status") or "unavailable"),
            "cache_updated": False,
        }

    next_cycle = baseline.get("next_cycle")
    if not isinstance(next_cycle, Mapping) or not next_cycle.get("ovulation_date"):
        emit("[cycle-refresh] skipped (calendar baseline ovulation unavailable)")
        return {
            "status": "skipped",
            "reason": "calendar_ovulation_unavailable",
            "source": NATIVE_REPLAY_SOURCE,
            "generated_day": as_of_day.isoformat(),
            "cloud_setting_available": bool(curse_setting.get("available")),
            "cloud_setting_status": str(curse_setting.get("status") or "unavailable"),
            "cache_updated": False,
        }

    cycle_days = int(baseline["cycle_days"])
    period_days = int(baseline["period_days"])
    baseline_settings = (
        baseline.get("cycle_settings")
        if isinstance(baseline.get("cycle_settings"), Mapping)
        else {}
    )
    cycle_settings_source = str(
        baseline_settings.get("source") or "inferred_from_history"
    )
    cycle_settings_note = str(
        baseline_settings.get("note") or CYCLE_SETTINGS_NOTE
    )
    cycle_days_source = str(
        baseline_settings.get("cycle_days_source") or "history_calc"
    )
    period_days_source = str(
        baseline_settings.get("period_days_source") or "history_calc"
    )
    next_period = next_cycle["predicted_period"]
    next_start = local_midnight_epoch(date.fromisoformat(str(next_period["start"])), tz)
    next_end = local_midnight_epoch(date.fromisoformat(str(next_period["end"])), tz)
    next_ovulation = local_midnight_epoch(
        date.fromisoformat(str(next_cycle["ovulation_date"])),
        tz,
    )
    starts, ends = extract_recent_paired_periods(
        menstrual_records,
        as_of=as_of_day,
        window_days=TEMPERATURE_WINDOW_DAYS,
        tz=tz,
    )

    fetch_fn = fetch_features_fn or _default_fetch_temperature_features
    replay_runner = replay_fn or _default_replay

    emit("[cycle-refresh] fetching 60-day temperature features")
    features = fetch_fn(client, as_of=as_of_epoch, tz_seconds=tz_seconds)
    if not isinstance(features, list):
        raise CycleRefreshError("fetch_temperature_features must return list[bytes]")
    if not features:
        emit("[cycle-refresh] skipped (no temperature features returned)")
        return {
            "status": "skipped",
            "reason": "no_temperature_features",
            "source": NATIVE_REPLAY_SOURCE,
            "generated_day": as_of_day.isoformat(),
            "feature_count": 0,
            "cache_updated": False,
        }

    emit(f"[cycle-refresh] replaying native menstrual algo ({len(features)} features)")
    rows = replay_runner(
        features=features,
        starts=starts,
        ends=ends,
        cycle_days=cycle_days,
        period_days=period_days,
        next_start=next_start,
        next_end=next_end,
        next_ovulation=next_ovulation,
        as_of=as_of_epoch,
        tz_seconds=tz_seconds,
    )

    structural = validate_algo_curse_structure(rows, timezone=tz)
    if not structural["valid"]:
        raise CycleRefreshError(
            f"native replay returned invalid algo_curse structure: {structural['reason']}"
        )

    cache_payload: dict[str, Any] = {
        "schema_version": "1.0",
        "source": NATIVE_REPLAY_SOURCE,
        "apk_version": ALGO_CURSE_COMPATIBLE_APK_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generated_day": as_of_day.isoformat(),
        "as_of": as_of_epoch,
        "timezone": tz.key,
        "cycle_settings_source": cycle_settings_source,
        "cycle_settings_note": cycle_settings_note,
        "cycle_days_source": cycle_days_source,
        "period_days_source": period_days_source,
        "cloud_setting_available": bool(curse_setting.get("available")),
        "cloud_setting_status": str(curse_setting.get("status") or "unavailable"),
        "latest_temperature_characteristic_at": latest_temp_char_at,
        "temperature_characteristic_count": temp_char_count,
        "latest_menstruation_at": latest_menstruation_at,
        "menstruation_record_count": len(menstrual_records),
        "feature_count": len(features),
        "paired_period_count_60d": len(starts),
        "rows": [dict(row) for row in rows],
    }
    if curse_setting.get("error"):
        cache_payload["cloud_setting_error"] = str(curse_setting["error"])
    if curse_setting.get("available"):
        if curse_setting.get("configured_cycle_days") is not None:
            cache_payload["configured_cycle_days"] = int(curse_setting["configured_cycle_days"])
        if curse_setting.get("configured_period_days") is not None:
            cache_payload["configured_period_days"] = int(curse_setting["configured_period_days"])
        if isinstance(curse_setting.get("prediction_enabled"), bool):
            cache_payload["prediction_enabled"] = curse_setting["prediction_enabled"]
        if isinstance(curse_setting.get("algo_prediction_enabled"), bool):
            cache_payload["algo_prediction_enabled"] = curse_setting["algo_prediction_enabled"]

    all_starts, _ = _parse_cycles(menstrual_records, tz=tz)
    validation = validate_algo_curse_rows(
        cache_payload["rows"],
        as_of=as_of_day,
        recorded_starts=all_starts,
        timezone=tz,
        metadata=cache_payload,
    )
    if not validation["valid"]:
        emit(
            f"[cycle-refresh] replay rejected without overwriting cache "
            f"(reason={validation['reason']})"
        )
        return {
            "status": "skipped",
            "reason": str(validation["reason"]),
            "source": NATIVE_REPLAY_SOURCE,
            "generated_day": as_of_day.isoformat(),
            "feature_count": len(features),
            "paired_period_count_60d": len(starts),
            "row_count": len(cache_payload["rows"]),
            "algo_valid": False,
            "algo_reason": validation["reason"],
            "cycle_settings_source": cycle_settings_source,
            "cycle_days_source": cycle_days_source,
            "period_days_source": period_days_source,
            "cloud_setting_available": bool(curse_setting.get("available")),
            "cloud_setting_status": str(curse_setting.get("status") or "unavailable"),
            "cache_updated": False,
            "existing_cache_preserved": existing_cache is not None,
        }

    _atomic_write_json(cache_path, cache_payload)

    emit("[cycle-refresh] cache updated (valid=True)")
    out: dict[str, Any] = {
        "status": "ok",
        "source": NATIVE_REPLAY_SOURCE,
        "generated_day": as_of_day.isoformat(),
        "feature_count": len(features),
        "paired_period_count_60d": len(starts),
        "row_count": len(cache_payload["rows"]),
        "algo_valid": True,
        "algo_reason": None,
        "cycle_settings_source": cycle_settings_source,
        "cycle_days_source": cycle_days_source,
        "period_days_source": period_days_source,
        "cloud_setting_available": bool(curse_setting.get("available")),
        "cloud_setting_status": str(curse_setting.get("status") or "unavailable"),
        "cache_updated": True,
    }
    if curse_setting.get("available"):
        out["configured_cycle_days"] = curse_setting.get("configured_cycle_days")
        out["configured_period_days"] = curse_setting.get("configured_period_days")
        out["prediction_enabled"] = curse_setting.get("prediction_enabled")
        out["algo_prediction_enabled"] = curse_setting.get("algo_prediction_enabled")
    return out


def _parse_as_of_arg(raw: str | None, tz: ZoneInfo) -> int | None:
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if text.isdigit():
        return int(text)
    try:
        parsed_dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed_day = date.fromisoformat(text)
        parsed_dt = datetime.combine(parsed_day, dt_time(23, 59, 59), tzinfo=tz)
    else:
        if parsed_dt.tzinfo is None:
            parsed_dt = parsed_dt.replace(tzinfo=tz)
    return int(parsed_dt.timestamp())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m mi_health_link.cycle_refresh")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass same-day and latest-index throttling.",
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="Optional target timestamp (Unix seconds, ISO datetime, or YYYY-MM-DD).",
    )
    parser.add_argument(
        "--cache-file",
        default=None,
        help="Optional local JSON cache path (defaults to MI_HEALTH_ALGO_CURSE_FILE).",
    )
    parser.add_argument(
        "--apk-path",
        default=None,
        help="Optional Mi Fitness APK path (defaults to MI_HEALTH_MENSTRUAL_APK).",
    )
    return parser


def run(args: argparse.Namespace) -> int:
    settings = load_settings()
    if args.apk_path:
        os.environ["MI_HEALTH_MENSTRUAL_APK"] = str(args.apk_path)

    if not (os.getenv("MI_HEALTH_MENSTRUAL_APK") or "").strip():
        print(
            "MI_HEALTH_MENSTRUAL_APK is required for native cycle replay.",
            file=sys.stderr,
        )
        return 2

    try:
        reader = build_health_reader(settings, supabase_cls=NormalizedHealthReader)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if reader is None:
        print(
            "Storage backend is required for cycle refresh "
            "(configure DATABASE_URL or Supabase).",
            file=sys.stderr,
        )
        return 2

    tz_name = os.getenv("WAKE_TIMEZONE", "Asia/Shanghai")
    tz = ZoneInfo(tz_name)
    try:
        as_of_epoch = _parse_as_of_arg(args.as_of, tz)
    except ValueError as exc:
        print(f"Invalid --as-of value: {exc}", file=sys.stderr)
        return 2

    creds = load_credentials(settings.credentials_file, settings.region)

    def progress(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    try:
        with XiaomiHealthClient(settings, creds) as client:
            result = refresh_cycle_cache(
                client=client,
                reader=reader,
                cache_file=args.cache_file,
                as_of=as_of_epoch,
                tz=tz,
                force=bool(args.force),
                progress=progress,
            )
    except Exception as exc:
        print(f"Cycle refresh failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False))
    return 0


def main() -> None:
    args = build_parser().parse_args()
    raise SystemExit(run(args))


if __name__ == "__main__":
    main()

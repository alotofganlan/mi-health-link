from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
import copy
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import hashlib
import json
import math
import os
from threading import Lock
import time
from typing import Any, Protocol
import weakref
from zoneinfo import ZoneInfo

import httpx

from .config import load_credentials, load_settings
from .xiaomi import XiaomiHealthClient, XiaomiResponse


SHANGHAI = ZoneInfo("Asia/Shanghai")

DAILY_REPORT_PATH = "/app/v1/data/get_aggregated_fitness_data_by_time"
DAILY_REPORT_TAG = "daily_report"
DAILY_REPORT_SOURCE = "xiaomi_daily_report"
DAILY_REPORT_LIMIT = 100

DAILY_KEYS: tuple[str, ...] = (
    "sleep",
    "heart_rate",
    "spo2",
    "stress",
    "steps",
    "calories",
    "valid_stand",
    "intensity",
)

SLEEP_WHITELIST: frozenset[str] = frozenset({
    "sleep_score",
    "total_duration",
    "today_deep_ratio",
    "sleep_deep_duration",
    "sleep_light_duration",
    "sleep_rem_duration",
    "sleep_awake_duration",
    "avg_hr",
    "min_hr",
    "max_hr",
    "avg_spo2",
    "min_spo2",
    "max_spo2",
    "sleep_stage",
    "long_sleep_evaluation",
    "day_sleep_evaluation",
    "segment_details",
})

SLEEP_SEGMENT_DETAIL_WHITELIST: frozenset[str] = frozenset({
    "avg_breath",
    "avg_hr",
    "avg_spo2",
    "bedtime",
    "sleep_deep_duration",
    "deep_ratio",
    "duration",
    "sleep_light_duration",
    "light_ratio",
    "max_hr",
    "max_spo2",
    "min_hr",
    "min_spo2",
    "sleep_rem_duration",
    "rem_ratio",
    "timezone",
    "awake_count",
    "sleep_awake_duration",
    "wake_up_time",
})

HEART_RATE_WHITELIST: frozenset[str] = frozenset({
    "abnormal_fib_count",
    "abnormal_hr_count",
    "aerobic_hr_zone_duration",
    "anaerobic_hr_zone_duration",
    "avg_hr",
    "avg_rhr",
    "extreme_hr_zone_duration",
    "fat_burning_hr_zone_duration",
    "latest_hr",
    "max_hr",
    "min_hr",
    "warm_up_hr_zone_duration",
})

LATEST_HR_WHITELIST: frozenset[str] = frozenset({"bpm", "time"})

SPO2_WHITELIST: frozenset[str] = frozenset({
    "avg_spo2",
    "lack_spo2_count",
    "latest_spo2",
    "max_spo2",
    "min_spo2",
})

LATEST_SPO2_WHITELIST: frozenset[str] = frozenset({"spo2", "time"})

STRESS_WHITELIST: frozenset[str] = frozenset({
    "avg_stress",
    "max_stress",
    "min_stress",
    "stress_scale",
})

STRESS_SCALE_WHITELIST: frozenset[str] = frozenset({
    "mild",
    "moderate",
    "relax",
    "severe",
})

STEPS_WHITELIST: frozenset[str] = frozenset({
    "calories",
    "distance",
    "steps",
})

CALORIES_WHITELIST: frozenset[str] = frozenset({
    "calories",
})

VALID_STAND_WHITELIST: frozenset[str] = frozenset({
    "count",
})

INTENSITY_WHITELIST: frozenset[str] = frozenset({
    "duration",
})

DAILY_KEY_WHITELISTS: dict[str, frozenset[str]] = {
    "sleep": SLEEP_WHITELIST,
    "heart_rate": HEART_RATE_WHITELIST,
    "spo2": SPO2_WHITELIST,
    "stress": STRESS_WHITELIST,
    "steps": STEPS_WHITELIST,
    "calories": CALORIES_WHITELIST,
    "valid_stand": VALID_STAND_WHITELIST,
    "intensity": INTENSITY_WHITELIST,
}

_FORBIDDEN_NESTED_KEYS: frozenset[str] = frozenset({
    "sid",
    "source_sid",
    "source_sid_list",
    "did",
    "device_id",
    "dbkey",
    "db_key",
    "dbtime",
    "db_time",
    "user_id",
    "userid",
    "uid",
    "c_user_id",
    "xiaomi_id",
    "mac",
    "mac_address",
    "token",
    "service_token",
    "pass_token",
    "ssecurity",
})

DEFAULT_TIMEOUT_SECONDS = 5.0
MIN_TIMEOUT_SECONDS = 0.5
MAX_TIMEOUT_SECONDS = 10.0

DEFAULT_CACHE_TTL_SECONDS = 300.0
DEFAULT_MAX_PAGES = 20
_MAX_CACHE_ENTRIES = 1024
_MAX_PER_DAY_CACHE_SPAN = 90

TIMEOUT_ENV_VARS = ("MI_HEALTH_DAILY_REPORT_TIMEOUT_SECONDS",)


class XiaomiClientLike(Protocol):
    def encrypted_post(self, path: str, payload: dict[str, Any]) -> XiaomiResponse: ...


@dataclass(frozen=True)
class _CachedDayEntry:
    value: dict[str, Any] | None
    expires_at: float
    client_ref: weakref.ReferenceType[Any] | None = None


_CACHE_LOCK = Lock()
_DAY_CACHE: dict[tuple[str, str, date], _CachedDayEntry] = {}


def clear_daily_reports_cache() -> None:
    """Clear all in-memory daily-report cache entries."""
    with _CACHE_LOCK:
        _DAY_CACHE.clear()


def _resolve_timeout_seconds(timeout: float | None) -> float:
    candidate: Any = timeout
    if candidate is None:
        for env_name in TIMEOUT_ENV_VARS:
            raw = (os.getenv(env_name) or "").strip()
            if raw:
                try:
                    candidate = float(raw)
                except ValueError:
                    candidate = None
                break
    if candidate is None or isinstance(candidate, bool):
        return DEFAULT_TIMEOUT_SECONDS
    try:
        numeric = float(candidate)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS
    if not math.isfinite(numeric) or numeric <= 0:
        return DEFAULT_TIMEOUT_SECONDS
    return max(MIN_TIMEOUT_SECONDS, min(MAX_TIMEOUT_SECONDS, numeric))


@contextmanager
def _scoped_client_timeout(client: Any, timeout_seconds: float) -> Iterator[None]:
    http_client = getattr(client, "client", None)
    if not isinstance(http_client, httpx.Client):
        yield
        return
    previous_timeout = http_client.timeout
    http_client.timeout = httpx.Timeout(timeout_seconds)
    try:
        yield
    finally:
        http_client.timeout = previous_timeout


def _make_client_ref(client: Any | None) -> tuple[weakref.ReferenceType[Any] | None, bool]:
    if client is None:
        return None, True
    try:
        return weakref.ref(client), True
    except TypeError:
        return None, False


def _entry_matches_client(
    entry_ref: weakref.ReferenceType[Any] | None,
    client: Any | None,
) -> bool:
    if client is None:
        return entry_ref is None
    if entry_ref is None:
        return False
    return entry_ref() is client


def _default_scope_key(region: str, credentials_path: str) -> str:
    digest = hashlib.sha256(f"{region}\0{credentials_path}".encode("utf-8")).hexdigest()[:24]
    return f"default:{digest}"


def _client_scope_key(client: Any) -> str:
    return f"client:{id(client)}"


def _prune_cache(now: float) -> None:
    stale_keys = [
        cache_key
        for cache_key, entry in _DAY_CACHE.items()
        if entry.expires_at <= now or (entry.client_ref is not None and entry.client_ref() is None)
    ]
    for cache_key in stale_keys:
        _DAY_CACHE.pop(cache_key, None)

    while len(_DAY_CACHE) > _MAX_CACHE_ENTRIES:
        _DAY_CACHE.pop(next(iter(_DAY_CACHE)))


def _get_cached_days(
    scope: str,
    key: str,
    days: Sequence[date],
    *,
    now: float,
    client: Any | None,
) -> dict[date, dict[str, Any] | None] | None:
    """Return cached per-day mapping only if every requested day is a live hit."""
    with _CACHE_LOCK:
        result: dict[date, dict[str, Any] | None] = {}
        for day in days:
            cache_key = (scope, key, day)
            entry = _DAY_CACHE.get(cache_key)
            if entry is None:
                return None
            if entry.expires_at <= now or not _entry_matches_client(entry.client_ref, client):
                _DAY_CACHE.pop(cache_key, None)
                return None
            result[day] = copy.deepcopy(entry.value) if entry.value is not None else None
        return result


def _set_cached_days(
    scope: str,
    key: str,
    days: Sequence[date],
    values_by_day: Mapping[date, dict[str, Any]],
    *,
    now: float,
    ttl_seconds: float,
    client_ref: weakref.ReferenceType[Any] | None,
) -> None:
    if ttl_seconds <= 0 or len(days) > _MAX_PER_DAY_CACHE_SPAN:
        return
    expires_at = now + ttl_seconds
    with _CACHE_LOCK:
        _prune_cache(now)
        for day in days:
            val = values_by_day.get(day)
            _DAY_CACHE[(scope, key, day)] = _CachedDayEntry(
                value=copy.deepcopy(val) if val is not None else None,
                expires_at=expires_at,
                client_ref=client_ref,
            )
        _prune_cache(now)


def _normalize_day(value: date) -> date:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(SHANGHAI).date()
        return value.date()
    if isinstance(value, date):
        return value
    raise TypeError("start_day and end_day must be datetime.date instances")


def _iter_days(start_day: date, end_day: date) -> list[date]:
    span = (end_day - start_day).days + 1
    return [start_day + timedelta(days=offset) for offset in range(span)]


def _shanghai_window_seconds(start_day: date, end_day: date) -> tuple[int, int]:
    start_dt = datetime(start_day.year, start_day.month, start_day.day, 0, 0, 0, tzinfo=SHANGHAI)
    end_dt = datetime(end_day.year, end_day.month, end_day.day, 23, 59, 59, tzinfo=SHANGHAI)
    return int(start_dt.timestamp()), int(end_dt.timestamp())


def _parse_timestamp_seconds(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        numeric = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            numeric = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(numeric) or numeric < 0:
        return None
    return numeric


def _shanghai_day_from_timestamp(ts: float) -> date | None:
    try:
        return datetime.fromtimestamp(ts, tz=SHANGHAI).date()
    except (OverflowError, OSError, ValueError):
        return None


def _strip_forbidden_recursive(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _FORBIDDEN_NESTED_KEYS:
                continue
            if v is None:
                continue
            cleaned[key_str] = _strip_forbidden_recursive(v)
        return cleaned
    if isinstance(value, list):
        return [_strip_forbidden_recursive(item) for item in value]
    return value


def _maybe_decode_json_container(raw: Any, *, expect: type) -> Any:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, expect) else None
    return raw if isinstance(raw, expect) else None


def _sanitize_nested_mapping(
    raw: Any,
    *,
    whitelist: frozenset[str],
    allow_numeric_scalar: bool = False,
) -> Any | None:
    if allow_numeric_scalar and isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return raw if math.isfinite(float(raw)) else None

    mapping = _maybe_decode_json_container(raw, expect=Mapping)
    if mapping is None:
        return None

    sanitized: dict[str, Any] = {}
    for field_name, field_value in mapping.items():
        if not isinstance(field_name, str) or field_name not in whitelist:
            continue
        if field_value is None:
            continue
        sanitized[field_name] = _strip_forbidden_recursive(field_value)
    return sanitized or None


def _sanitize_sleep_segment_details(raw: Any) -> list[dict[str, Any]] | None:
    items = _maybe_decode_json_container(raw, expect=list)
    if items is None:
        return None

    sanitized_segments: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        cleaned = _sanitize_nested_mapping(item, whitelist=SLEEP_SEGMENT_DETAIL_WHITELIST)
        if cleaned is not None:
            sanitized_segments.append(cleaned)
    return sanitized_segments or None


def sanitize_daily_report_value(key: str, raw_value: Any) -> dict[str, Any] | None:
    """Decode and whitelist-sanitize one Xiaomi daily_report row's ``value`` field.

    Strips all non-whitelisted fields and identifiers (including ``sid``,
    ``source_sid_list``, ``dbKey``, ``dbTime``, device/user IDs). Returns None
    when the value is malformed or contains no valid whitelisted fields.
    """
    whitelist = DAILY_KEY_WHITELISTS.get(key)
    if whitelist is None:
        return None

    payload = _maybe_decode_json_container(raw_value, expect=Mapping)
    if payload is None:
        return None

    sanitized: dict[str, Any] = {}
    for field_name, field_value in payload.items():
        if not isinstance(field_name, str) or field_name not in whitelist:
            continue
        if field_value is None:
            continue

        if key == "heart_rate" and field_name == "latest_hr":
            nested = _sanitize_nested_mapping(
                field_value,
                whitelist=LATEST_HR_WHITELIST,
                allow_numeric_scalar=True,
            )
            if nested is not None:
                sanitized[field_name] = nested
            continue

        if key == "spo2" and field_name == "latest_spo2":
            nested = _sanitize_nested_mapping(
                field_value,
                whitelist=LATEST_SPO2_WHITELIST,
                allow_numeric_scalar=True,
            )
            if nested is not None:
                sanitized[field_name] = nested
            continue

        if key == "stress" and field_name == "stress_scale":
            nested = _sanitize_nested_mapping(
                field_value,
                whitelist=STRESS_SCALE_WHITELIST,
            )
            if nested is not None:
                sanitized[field_name] = nested
            continue

        if key == "sleep" and field_name == "segment_details":
            segments = _sanitize_sleep_segment_details(field_value)
            if segments is not None:
                sanitized[field_name] = segments
            continue

        sanitized[field_name] = _strip_forbidden_recursive(field_value)

    return sanitized or None


def _parse_page_response(
    response: Any,
) -> tuple[list[Any] | None, bool, str, str | None]:
    """Validate one encrypted_post response into (data_list, has_more, next_key, error_code)."""
    status_code = getattr(response, "status_code", None)
    if status_code in (401, 403):
        return None, False, "", "auth_failed"
    if not isinstance(status_code, int) or not (200 <= status_code < 300):
        return None, False, "", "request_failed"

    body = getattr(response, "json_data", None)
    if not isinstance(body, Mapping):
        return None, False, "", "invalid_response"

    code = body.get("code")
    if code not in (None, 0):
        return None, False, "", "request_failed"

    result = body.get("result")
    if not isinstance(result, Mapping):
        return None, False, "", "invalid_response"

    raw_has_more = result.get("has_more")
    has_more = bool(raw_has_more)
    raw_next_key = result.get("next_key")
    next_key = str(raw_next_key) if raw_next_key not in (None, "") else ""

    data_list = result.get("data_list")
    if data_list is None:
        if has_more or next_key:
            return None, False, "", "invalid_response"
        return [], False, "", None

    if not isinstance(data_list, list):
        return None, False, "", "invalid_response"

    return data_list, has_more, next_key, None


def _fetch_one_key(
    client: Any,
    *,
    key: str,
    start_day: date,
    end_day: date,
    start_time: int,
    end_time: int,
    timeout_seconds: float,
    max_pages: int,
) -> tuple[dict[date, dict[str, Any]] | None, str | None]:
    effective_max_pages = max(1, int(max_pages))
    next_key = ""
    seen_cursors: set[str] = set()
    best_by_day: dict[date, tuple[tuple[float, float, int], dict[str, Any]]] = {}
    seq_index = 0

    for _page in range(effective_max_pages):
        payload = {
            "tag": DAILY_REPORT_TAG,
            "key": key,
            "reverse": False,
            "limit": DAILY_REPORT_LIMIT,
            "next_key": next_key,
            "start_time": start_time,
            "end_time": end_time,
        }
        try:
            with _scoped_client_timeout(client, timeout_seconds):
                response = client.encrypted_post(DAILY_REPORT_PATH, payload)
        except httpx.TimeoutException:
            return None, "request_timeout"
        except Exception:
            return None, "request_failed"

        data_list, has_more, candidate_next_key, error = _parse_page_response(response)
        if error is not None or data_list is None:
            return None, error or "request_failed"

        for row in data_list:
            seq_index += 1
            if not isinstance(row, Mapping):
                continue

            row_ts = _parse_timestamp_seconds(row.get("time"))
            if row_ts is None:
                continue

            row_day = _shanghai_day_from_timestamp(row_ts)
            if row_day is None or row_day < start_day or row_day > end_day:
                continue

            sanitized = sanitize_daily_report_value(key, row.get("value"))
            if sanitized is None:
                continue

            update_ts = _parse_timestamp_seconds(row.get("update_time"))
            effective_update_ts = update_ts if (update_ts is not None and update_ts > 0) else row_ts
            rank = (effective_update_ts, row_ts, seq_index)

            existing = best_by_day.get(row_day)
            if existing is None or rank >= existing[0]:
                best_by_day[row_day] = (rank, sanitized)

        if not has_more:
            return {day: value for day, (_rank, value) in best_by_day.items()}, None

        if not candidate_next_key.strip():
            return None, "pagination_loop"
        if candidate_next_key in seen_cursors:
            return None, "pagination_loop"

        seen_cursors.add(candidate_next_key)
        next_key = candidate_next_key

    return None, "pagination_limit_exceeded"


def fetch_daily_reports(
    keys: Sequence[str],
    start_day: date,
    end_day: date,
    *,
    client: XiaomiClientLike | None = None,
    timeout: float | None = None,
    use_cache: bool = True,
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
    max_pages: int = DEFAULT_MAX_PAGES,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Fetch read-only Xiaomi aggregated daily reports for ``keys`` over ``[start_day, end_day]``.

    Returns::

        {
            "days": {"YYYY-MM-DD": {"sleep": {...}, "steps": {...}}},
            "errors": {"key": "safe_error_code"},
            "source": "xiaomi_daily_report",
        }

    Both ``start_day`` and ``end_day`` are inclusive Shanghai calendar dates.
    Keys with no valid data on a given day are omitted. Identifiers and
    non-whitelisted fields are stripped, failures are isolated per key, and
    only sanitized values are cached in memory for a short TTL.
    """
    if isinstance(keys, (str, bytes)):
        raise TypeError("keys must be a sequence of daily report key names, not a string")

    norm_start = _normalize_day(start_day)
    norm_end = _normalize_day(end_day)
    if norm_end < norm_start:
        raise ValueError("end_day must be on or after start_day")

    errors: dict[str, str] = {}
    valid_keys: list[str] = []
    seen_keys: set[str] = set()

    for raw_key in keys:
        if not isinstance(raw_key, str):
            errors["<invalid>"] = "unsupported_key"
            continue
        key = raw_key.strip()
        if not key:
            errors["<empty>"] = "unsupported_key"
            continue
        if key in seen_keys:
            continue
        seen_keys.add(key)
        if key not in DAILY_KEY_WHITELISTS:
            errors[key] = "unsupported_key"
            continue
        valid_keys.append(key)

    if not valid_keys:
        return {
            "days": {},
            "errors": errors,
            "source": DAILY_REPORT_SOURCE,
        }

    now_fn = clock or time.monotonic
    now = float(now_fn())
    timeout_seconds = _resolve_timeout_seconds(timeout)
    ttl_seconds = max(0.0, float(cache_ttl_seconds))
    requested_days = _iter_days(norm_start, norm_end)
    start_time, end_time = _shanghai_window_seconds(norm_start, norm_end)

    settings = None
    settings_failed = False
    if client is None:
        try:
            settings = load_settings()
            scope = _default_scope_key(settings.region, str(settings.credentials_file))
        except Exception:
            settings_failed = True
            scope = ""
        client_ref, cacheable = None, (not settings_failed)
    else:
        scope = _client_scope_key(client)
        client_ref, cacheable = _make_client_ref(client)

    can_cache_days = bool(
        use_cache
        and cacheable
        and ttl_seconds > 0
        and len(requested_days) <= _MAX_PER_DAY_CACHE_SPAN
    )

    per_day_output: dict[date, dict[str, dict[str, Any]]] = {}
    keys_to_fetch: list[str] = []

    for key in valid_keys:
        if can_cache_days:
            cached = _get_cached_days(scope, key, requested_days, now=now, client=client)
            if cached is not None:
                for day, value in cached.items():
                    if value is not None:
                        per_day_output.setdefault(day, {})[key] = value
                continue
        keys_to_fetch.append(key)

    if keys_to_fetch:
        owned_client: XiaomiHealthClient | None = None
        active_client: Any = client
        if active_client is None:
            if settings_failed or settings is None:
                for key in keys_to_fetch:
                    errors[key] = "credentials_unavailable"
            else:
                try:
                    credentials = load_credentials(settings.credentials_file, settings.region)
                    owned_client = XiaomiHealthClient(
                        settings,
                        credentials,
                        retry_progress=lambda _message: None,
                    )
                    active_client = owned_client
                except Exception:
                    for key in keys_to_fetch:
                        errors[key] = "credentials_unavailable"

        if active_client is not None:
            try:
                for key in keys_to_fetch:
                    fetched_by_day, error = _fetch_one_key(
                        active_client,
                        key=key,
                        start_day=norm_start,
                        end_day=norm_end,
                        start_time=start_time,
                        end_time=end_time,
                        timeout_seconds=timeout_seconds,
                        max_pages=max_pages,
                    )
                    if error is not None or fetched_by_day is None:
                        errors[key] = error or "request_failed"
                        continue

                    if can_cache_days:
                        _set_cached_days(
                            scope,
                            key,
                            requested_days,
                            fetched_by_day,
                            now=now,
                            ttl_seconds=ttl_seconds,
                            client_ref=client_ref,
                        )

                    for day, value in fetched_by_day.items():
                        per_day_output.setdefault(day, {})[key] = copy.deepcopy(value)
            finally:
                if owned_client is not None:
                    try:
                        owned_client.close()
                    except Exception:
                        pass

    formatted_days: dict[str, dict[str, dict[str, Any]]] = {
        day.isoformat(): per_day_output[day]
        for day in sorted(per_day_output)
        if per_day_output[day]
    }
    return {
        "days": formatted_days,
        "errors": errors,
        "source": DAILY_REPORT_SOURCE,
    }

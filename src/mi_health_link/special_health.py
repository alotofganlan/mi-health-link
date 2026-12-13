from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from typing import Any, Protocol

from .auto_discovery import DiscoveryError, XiaomiAuthExpiredError
from .xiaomi import XiaomiResponse


STAT_DATA_BY_TIME_PATH = "/app/v1/statistics/get_stat_data_by_time"
PROJECT_DATA_BY_TIME_PATH = "/app/v1/data/get_project_data_by_time"
MEDICAL_DATA_BY_TIME_PATH = "/app/v1/data/get_medical_data_by_time"

SLEEP_STAT_TAG = "sleep_stat"
DEFAULT_STAT_LIMIT = 50
DEFAULT_PROJECT_LIMIT = 30
DEFAULT_MAX_PAGES = 200
_MILLISECOND_THRESHOLD = 10_000_000_000

SPECIAL_KEYS: frozenset[str] = frozenset(
    "sleep_animal sleep_diary sleep_wake_circle mc_ecg mc_blood_pressure".split()
)

# Verified from APK 3.62.0 SleepAnimalType.
SLEEP_ANIMAL_TYPE_NAMES: dict[int, str] = {
    1: "penguin",
    2: "brown_bear",
    3: "sheep",
    4: "night_owl",
    5: "koala",
    6: "shark",
}

# Identity / sensitive / raw medical download fields stripped before storage.
_STRIPPED_VALUE_KEYS: frozenset[str] = frozenset(
    {
        "uid",
        "user_id",
        "userid",
        "c_user_id",
        "cuserid",
        "did",
        "device_id",
        "deviceid",
        "sid",
        "phone_id",
        "phoneid",
        "client_id",
        "clientid",
        "mac",
        "bssid",
        "imei",
        "sn",
        "serial_number",
        "serialnumber",
        "open_id",
        "openid",
        "union_id",
        "unionid",
        "email",
        "phone",
        "mobile",
        "nickname",
        "account",
        "token",
        "access_token",
        "service_token",
        "file_url",
        "download_url",
        "fds_url",
        "presigned_url",
        "pre_signed_url",
        "obj_key",
        "obj_name",
        "object_key",
        "object_name",
        "raw_file",
        "ecg_file",
        "waveform_url",
    }
)


@dataclass(frozen=True)
class SpecialEndpointSpec:
    path: str
    kind: str  # "stat" | "project" | "medical"
    tag: str | None = None
    limit: int | None = None


SPECIAL_ENDPOINT_SPECS: dict[str, SpecialEndpointSpec] = {
    "sleep_animal": SpecialEndpointSpec(
        path=STAT_DATA_BY_TIME_PATH,
        kind="stat",
        tag=SLEEP_STAT_TAG,
        limit=DEFAULT_STAT_LIMIT,
    ),
    "sleep_diary": SpecialEndpointSpec(
        path=PROJECT_DATA_BY_TIME_PATH,
        kind="project",
        limit=DEFAULT_PROJECT_LIMIT,
    ),
    "sleep_wake_circle": SpecialEndpointSpec(
        path=PROJECT_DATA_BY_TIME_PATH,
        kind="project",
        limit=DEFAULT_PROJECT_LIMIT,
    ),
    "mc_ecg": SpecialEndpointSpec(
        path=MEDICAL_DATA_BY_TIME_PATH,
        kind="medical",
    ),
    "mc_blood_pressure": SpecialEndpointSpec(
        path=MEDICAL_DATA_BY_TIME_PATH,
        kind="medical",
    ),
}


class SpecialClientLike(Protocol):
    def encrypted_post(self, path: str, payload: dict[str, Any]) -> XiaomiResponse: ...


class SpecialStoreLike(Protocol):
    def upsert_normalized_records(self, records: list[dict[str, Any]]) -> int: ...


def _to_epoch_seconds(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        ts = value
    elif isinstance(value, float):
        ts = int(value)
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        ts = int(value.strip())
    else:
        return None
    if ts <= 0:
        return None
    if ts >= _MILLISECOND_THRESHOLD:
        ts //= 1000
    return ts


def _to_optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _parse_value(raw_value: Any) -> Any:
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        if not stripped:
            return {}
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            return raw_value
    return raw_value


def _sanitize_value(obj: Any, *, _depth: int = 0) -> Any:
    """Recursively strip identity/sensitive and raw medical file download fields."""
    if _depth > 8:
        return obj
    if isinstance(obj, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if key_str.lower() in _STRIPPED_VALUE_KEYS:
                continue
            cleaned[key_str] = _sanitize_value(v, _depth=_depth + 1)
        return cleaned
    if isinstance(obj, list):
        return [_sanitize_value(item, _depth=_depth + 1) for item in obj]
    return obj


def _build_metrics(
    key: str,
    value: Any,
    *,
    tag: str | None,
    project_id: int | None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}

    if key == "sleep_animal":
        animal_code = _to_optional_int(value.get("animal_type"))
        sample_dates = value.get("sample_dates")
        clean_dates = (
            [d for d in sample_dates if isinstance(d, int) and not isinstance(d, bool)]
            if isinstance(sample_dates, list)
            else []
        )
        return {
            "animal_type_code": animal_code,
            "animal_type": (
                SLEEP_ANIMAL_TYPE_NAMES.get(animal_code)
                if animal_code is not None
                else None
            ),
            "stat_time": _to_epoch_seconds(value.get("stat_time")),
            "sample_date_count": len(clean_dates),
            "sample_dates": clean_dates,
            "tag": tag or SLEEP_STAT_TAG,
        }

    if key == "sleep_diary":
        lights_off_duration = value.get(
            "fall_asleep_duration_after_turnning_off_lights"
        )
        if lights_off_duration is None:
            lights_off_duration = value.get(
                "fall_asleep_duration_after_turning_off_lights"
            )
        metrics: dict[str, Any] = {
            "sleep_quality": value.get("sleep_quality"),
            "insomnia_difficulty": value.get("insomnia_difficulty"),
            "awake_count": value.get("awake_count"),
            "pre_sleep_routine_time": value.get("pre_sleep_routine_time"),
            "morning_wake_up_time": value.get("morning_wake_up_time"),
            "morning_getting_up_time": value.get("morning_getting_up_time"),
            "fall_asleep_duration_after_lights_off": lights_off_duration,
            "fall_asleep_duration_after_wake_up": value.get(
                "fall_asleep_duration_after_wake_up"
            ),
            "nap_situation": value.get("nap_situation"),
            "medication_before_bedtime": value.get("medication_before_bedtime"),
        }
        if project_id is not None:
            metrics["project_id"] = project_id
        return {k: v for k, v in metrics.items() if v is not None}

    if key == "sleep_wake_circle":
        metrics = {
            "cycle_day": value.get("cycle_day"),
            "status": value.get("status"),
        }
        if project_id is not None:
            metrics["project_id"] = project_id
        return {k: v for k, v in metrics.items() if v is not None}

    if key in ("mc_ecg", "mc_blood_pressure"):
        # Retain structured summary metrics only; never trigger or expose raw medical file downloads.
        return dict(value)

    return dict(value)


def _extract_accurate_time(key: str, item: Mapping[str, Any], value: Any) -> int | None:
    """Resolve accurate Unix-second timestamp for a special record."""
    if key in ("mc_ecg", "mc_blood_pressure") and isinstance(value, Mapping):
        measure_ts = _to_epoch_seconds(value.get("start_measure_time"))
        if measure_ts is not None:
            return measure_ts

    item_ts = _to_epoch_seconds(item.get("time"))
    if item_ts is not None:
        return item_ts

    if isinstance(value, Mapping):
        for field in ("start_measure_time", "time", "stat_time"):
            ts = _to_epoch_seconds(value.get(field))
            if ts is not None:
                return ts
    return None


def _stable_dedup_id(
    *,
    key: str,
    record_time: int,
    tag: str | None,
    project_id: int | None,
) -> str:
    """Build a stable, PII-free deduplication ID matching APK entity primary keys.

    SupabaseStore._normalized_record_id() reads record['watermark'] first as
    source_record_id. Raw Xiaomi watermarks are unsuitable here because project
    endpoints return 0 for multiple records and stat watermarks change on
    recalculation.
    """
    spec = SPECIAL_ENDPOINT_SPECS[key]
    if spec.kind == "stat":
        effective_tag = tag or spec.tag or SLEEP_STAT_TAG
        return f"stat:{effective_tag}:{key}:{record_time}"
    if spec.kind == "project":
        pid = 0 if project_id is None else int(project_id)
        return f"project:{pid}:{key}:{record_time}"
    return f"medical:{key}:{record_time}"


def normalize_special_item(key: str, item: Any) -> dict[str, Any] | None:
    """Normalize one raw Xiaomi special-endpoint item for generic health_records storage.

    Returns None for non-dict rows, soft-deleted records (deleted=True), or
    items lacking a valid timestamp.
    """
    if key not in SPECIAL_KEYS:
        raise ValueError(f"Unsupported special health key: {key}")
    if not isinstance(item, Mapping):
        return None
    if item.get("deleted") is True:
        return None

    item_key = item.get("key")
    if item_key not in (None, "") and str(item_key) != key:
        return None

    parsed_value = _sanitize_value(_parse_value(item.get("value")))
    record_time = _extract_accurate_time(key, item, parsed_value)
    if record_time is None:
        return None

    spec = SPECIAL_ENDPOINT_SPECS[key]
    tag_raw = item.get("tag")
    tag = str(tag_raw) if isinstance(tag_raw, str) and tag_raw.strip() else spec.tag
    project_id = _to_optional_int(item.get("project_id"))
    update_time = _to_epoch_seconds(item.get("update_time"))
    if update_time is None and key == "sleep_animal" and isinstance(parsed_value, Mapping):
        update_time = _to_epoch_seconds(parsed_value.get("stat_time"))

    zone_offset = _to_optional_int(item.get("zone_offset"))
    zone_name_raw = item.get("zone_name")
    zone_name = (
        str(zone_name_raw).strip()
        if isinstance(zone_name_raw, str) and zone_name_raw.strip()
        else None
    )

    dedup_id = _stable_dedup_id(
        key=key,
        record_time=record_time,
        tag=tag,
        project_id=project_id,
    )
    metrics = _build_metrics(
        key,
        parsed_value,
        tag=tag,
        project_id=project_id,
    )

    return {
        "sid": None,  # Strip device/user identity sid before persisting to health_records.
        "tag": tag,
        "key": key,
        "time": record_time,
        "update_time": update_time,
        "watermark": dedup_id,
        "source_record_id": dedup_id,
        "zone_offset": zone_offset,
        "zone_name": zone_name,
        "value": parsed_value,
        "value_raw": parsed_value,
        "metrics": metrics,
    }


def _build_request_payload(
    *,
    key: str,
    start_time: int,
    end_time: int,
    next_key: str | None,
) -> tuple[str, dict[str, Any]]:
    spec = SPECIAL_ENDPOINT_SPECS[key]
    payload: dict[str, Any] = {
        "key": key,
        "start_time": int(start_time),
        "end_time": int(end_time),
        "reverse": True,
    }
    if spec.tag is not None:
        payload["tag"] = spec.tag
    if spec.limit is not None:
        payload["limit"] = spec.limit
    if next_key is not None:
        payload["next_key"] = next_key
    return spec.path, payload


def _require_special_result(
    response: XiaomiResponse,
    *,
    key: str,
    page: int,
) -> tuple[list[Any], bool, str | None]:
    """Validate response and cleanly distinguish valid empty data from errors."""
    operation = f"special health {key} page {page}"
    if response.status_code == 401:
        raise XiaomiAuthExpiredError(
            f"xiaomi_auth_expired: Xiaomi Cloud session expired during {operation}"
        )
    if not (200 <= response.status_code < 300):
        raise DiscoveryError(f"{operation} HTTP {response.status_code}")

    body = response.json_data
    if not isinstance(body, dict):
        raise DiscoveryError(f"{operation} returned non-JSON response")

    code = body.get("code")
    if code != 0:
        message = body.get("message") or f"API code {code}"
        raise DiscoveryError(f"{operation}: {message}")

    result = body.get("result")
    if not isinstance(result, dict):
        raise DiscoveryError(f"{operation} missing result object")

    if "data_list" not in result:
        raise DiscoveryError(f"{operation} missing data_list array")

    raw_has_more = result.get("has_more")
    raw_next_key = result.get("next_key")
    next_key = (
        str(raw_next_key)
        if raw_next_key not in (None, "")
        else None
    )

    data_list = result.get("data_list")
    if data_list is None:
        # Real Xiaomi Cloud statistics/get_stat_data_by_time returns
        # {"data_list": null, "has_more": false, "next_key": ""} on an empty window.
        # Only accept null data_list when pagination explicitly confirms an empty final page.
        if raw_has_more is not False or next_key is not None:
            raise DiscoveryError(f"{operation} returned null data_list with unexpected pagination")
        return [], False, None

    if not isinstance(data_list, list):
        raise DiscoveryError(f"{operation} missing data_list array")

    has_more = bool(raw_has_more)
    if has_more and next_key is None:
        raise DiscoveryError(f"{operation} indicated has_more without next_key")

    return data_list, has_more, next_key


def _dedupe_page_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate within a single upsert batch by source_record_id."""
    by_id: dict[str, dict[str, Any]] = {}
    for record in records:
        rid = str(record["source_record_id"])
        existing = by_id.get(rid)
        if existing is None:
            by_id[rid] = record
            continue
        existing_ut = existing.get("update_time") or 0
        new_ut = record.get("update_time") or 0
        if new_ut >= existing_ut:
            by_id[rid] = record
    return list(by_id.values())


def sync_special_window(
    *,
    client: SpecialClientLike,
    store: SpecialStoreLike,
    key: str,
    start_time: int,
    end_time: int,
    max_pages: int = DEFAULT_MAX_PAGES,
    progress: Callable[[str], None] | None = None,
) -> int:
    """Read-only sync of one special Xiaomi health key in [start_time, end_time].

    Fetches paginated records from the APK 3.62.0 dedicated endpoint, strips
    identity/raw-file fields, normalizes timestamps and stable dedup IDs, and
    writes via store.upsert_normalized_records(). Returns the number of
    processed records.
    """
    if key not in SPECIAL_KEYS:
        raise ValueError(f"Unsupported special health key: {key}")
    start_ts = int(start_time)
    end_ts = int(end_time)
    if start_ts < 0:
        raise ValueError("start_time must be non-negative")
    if end_ts < start_ts:
        raise ValueError("end_time must be greater than or equal to start_time")
    if max_pages <= 0:
        raise ValueError("max_pages must be positive")

    emit = progress or (lambda _msg: None)
    next_key: str | None = None
    seen_cursors: set[str] = set()
    processed_ids: set[str] = set()

    for page in range(1, max_pages + 1):
        path, payload = _build_request_payload(
            key=key,
            start_time=start_ts,
            end_time=end_ts,
            next_key=next_key,
        )
        emit(f"[special:{key} page {page}] requesting {start_ts}..{end_ts}")
        response = client.encrypted_post(path, payload)
        data_list, has_more, candidate_next_key = _require_special_result(
            response,
            key=key,
            page=page,
        )

        normalized_page: list[dict[str, Any]] = []
        for item in data_list:
            normalized = normalize_special_item(key, item)
            if normalized is None:
                continue
            # Guard against endpoints that ignore start_time/end_time bounds.
            rec_time = int(normalized["time"])
            if rec_time < start_ts or rec_time > end_ts:
                continue
            normalized_page.append(normalized)

        deduped_page = _dedupe_page_records(normalized_page)
        if deduped_page:
            store.upsert_normalized_records(deduped_page)
            for rec in deduped_page:
                processed_ids.add(str(rec["source_record_id"]))

        emit(
            f"[special:{key} page {page}] processed {len(deduped_page)} records "
            f"(raw={len(data_list)}, has_more={has_more})"
        )

        if not has_more:
            return len(processed_ids)

        assert candidate_next_key is not None
        if candidate_next_key in seen_cursors:
            raise DiscoveryError(f"special health {key} pagination cursor loop")
        seen_cursors.add(candidate_next_key)
        next_key = candidate_next_key

    raise DiscoveryError(
        f"special health {key} exceeded {max_pages} pages in window {start_ts}..{end_ts}"
    )

"""Read-only, allowlisted Xiaomi profile and active ring goals."""
from __future__ import annotations

from collections.abc import Mapping
from math import isfinite
from typing import Any

import httpx

from . import sleep_peer
from .config import load_credentials, load_settings
from .xiaomi import XiaomiHealthClient

# Mi Fitness UserProfile.*_GOAL_FIELD, independent of display order.
_FIELDS = {
    1: ("steps", "steps"),
    2: ("calories", "kcal"),
    3: ("valid_stand", "count"),
    4: ("intensity", "min"),
}


def _number(value: Any) -> int | float | None:
    if type(value) in (int, float) and value >= 0 and isfinite(value):
        return value
    return None


def parse_profile(data: Mapping[str, Any], *, include_birth: bool = False) -> dict[str, Any]:
    rings = []
    goals = data.get("regular_goal_list")
    for item in goals if isinstance(goals, list) else []:
        if not isinstance(item, Mapping) or type(item.get("field")) is not int:
            rings.append(None)  # Preserve the positions of the other rings.
            continue
        field = item["field"]
        metric, unit = _FIELDS.get(field, ("unknown", None))
        rings.append(dict(field=field, metric=metric, unit=unit, target=_number(item.get("target"))))

    initial = data.get("initial_weight")
    record = data.get("record_max_hrm")
    sex = data.get("sex")
    profile = {
        "height_cm": _number(data.get("height")),
        "weight_kg": _number(data.get("weight")),
        "initial_weight_kg": _number(initial.get("weight")) if isinstance(initial, Mapping) else None,
        "record_max_hrm_bpm": _number(record.get("hrm")) if isinstance(record, Mapping) else None,
        "sex": sex if sex in ("male", "female") else None,
        "age": sleep_peer.parse_age_from_profile(data),
    }
    if include_birth:
        birth = sleep_peer._parse_birth_date(data.get("birth"))
        profile["birth"] = birth.isoformat() if birth else None
    daily = {key: _number(data.get(key)) for key in (
        "daily_step_goal", "daily_cal_goal", "daily_stand_goal", "daily_sleep_goal"
    )}
    if not any(rings) and all(v is None for v in (*profile.values(), *daily.values())):
        return {"error": "profile_invalid_response"}
    return {
        "source": "xiaomi_cloud",
        "profile": profile,
        "daily_goals": daily,
        "regular_goal_list": rings,
        "third_ring": rings[2] if len(rings) >= 3 else None,
    }


def fetch_user_profile(*, include_birth: bool = False) -> dict[str, Any]:
    try:
        settings = load_settings()
        credentials = load_credentials(settings.credentials_file, settings.region)
    except Exception:
        return {"error": "credentials_unavailable"}
    try:
        with XiaomiHealthClient(settings, credentials, retry_progress=lambda _: None) as client:
            with sleep_peer._scoped_client_timeout(client, 10):
                response = sleep_peer._post_encrypted(
                    client, sleep_peer.USER_PROFILE_PATH, {},
                    sign_path=sleep_peer.USER_PROFILE_SIGN_PATH,
                )
        data, error = sleep_peer._response_result_or_error(response, prefix="profile")
        if data is None:
            return {"error": error or "profile_request_failed"}
        return parse_profile(data, include_birth=include_birth)
    except httpx.TimeoutException:
        return {"error": "profile_request_timeout"}
    except Exception:
        return {"error": "profile_request_failed"}

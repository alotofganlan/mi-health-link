from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
import hashlib
import inspect
import math
import os
import re
from threading import Lock
import time
from typing import Any, Protocol
import weakref
from zoneinfo import ZoneInfo

import httpx

from .config import load_credentials, load_settings
from .xiaomi import XiaomiHealthClient, XiaomiResponse


SHANGHAI = ZoneInfo("Asia/Shanghai")

SLEEP_DISTRIBUTION_PATH = "/app/v1/statistics/get_sleep_users_distribution"
SLEEP_DISTRIBUTION_TYPE = 1

USER_PROFILE_PATH = "/healthapp/user/get_miot_user_profile"
USER_PROFILE_SIGN_PATH = "/user/get_miot_user_profile"

SLEEP_PEER_SOURCE = "xiaomi_sleep_distribution"
UNAVAILABLE_SOURCE = "unavailable"

MIN_SCORE = 0
MAX_SCORE = 100
MIN_VALID_AGE = 1
MAX_VALID_AGE = 120

DEFAULT_TIMEOUT_SECONDS = 4.0
MIN_TIMEOUT_SECONDS = 0.5
MAX_TIMEOUT_SECONDS = 10.0

DEFAULT_CACHE_TTL_SECONDS = 6 * 60 * 60.0
DEFAULT_FAILURE_COOLDOWN_SECONDS = 60.0
_MAX_CACHE_ENTRIES = 32

AGE_ENV_VARS = ("MI_HEALTH_USER_AGE", "XIAOMI_USER_AGE")
BIRTHDAY_ENV_VARS = ("MI_HEALTH_USER_BIRTHDAY", "XIAOMI_USER_BIRTHDAY")
TIMEOUT_ENV_VARS = ("MI_HEALTH_SLEEP_PEER_TIMEOUT_SECONDS",)

_BIRTH_ISO_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_BIRTH_COMPACT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")


class XiaomiClientLike(Protocol):
    def encrypted_post(self, path: str, payload: dict[str, Any]) -> XiaomiResponse: ...


@dataclass(frozen=True)
class _CachedAge:
    age: int
    day: date
    expires_at: float
    client_ref: weakref.ReferenceType[Any] | None = None


@dataclass(frozen=True)
class _CachedDistribution:
    histogram: dict[int, int]
    day: date
    expires_at: float
    client_ref: weakref.ReferenceType[Any] | None = None


@dataclass(frozen=True)
class _CooldownEntry:
    expires_at: float
    client_ref: weakref.ReferenceType[Any] | None = None


_CACHE_LOCK = Lock()
_AGE_CACHE: dict[str, _CachedAge] = {}
_DISTRIBUTION_CACHE: dict[tuple[str, int], _CachedDistribution] = {}
_COOLDOWN_CACHE: dict[str, _CooldownEntry] = {}


def clear_sleep_peer_cache() -> None:
    """Clear all in-memory age, distribution, and cooldown cache entries."""
    with _CACHE_LOCK:
        _AGE_CACHE.clear()
        _DISTRIBUTION_CACHE.clear()
        _COOLDOWN_CACHE.clear()


def _ok(percent: int) -> dict[str, Any]:
    return {
        "percent": int(percent),
        "source": SLEEP_PEER_SOURCE,
        "reason": None,
    }


def _degraded(reason: str) -> dict[str, Any]:
    return {
        "percent": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": reason,
    }


def _strict_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text and (text.isdigit() or (text[0] in "+-" and text[1:].isdigit())):
            try:
                return int(text)
            except ValueError:
                return None
    return None


def _valid_age(value: Any) -> int | None:
    parsed = _strict_int(value)
    if parsed is None:
        return None
    if MIN_VALID_AGE <= parsed <= MAX_VALID_AGE:
        return parsed
    return None


def _parse_birth_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = _BIRTH_ISO_RE.match(text) or _BIRTH_COMPACT_RE.match(text)
    if not match:
        return None
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _age_from_birth_date(birth_date: date, *, today: date) -> int | None:
    if birth_date > today:
        return None
    years = today.year - birth_date.year - (
        (today.month, today.day) < (birth_date.month, birth_date.day)
    )
    return _valid_age(years)


def parse_age_from_profile(
    profile_payload: Any,
    *,
    today: date | None = None,
) -> int | None:
    """Extract real user age from a Xiaomi profile payload without guessing.

    Matches APK 3.62.0 UserProfile.getAge() completed-years calculation when
    ``birth`` is present, falling back only to an explicit valid ``age`` field.
    Returns None if no valid real age can be derived.
    """
    if not isinstance(profile_payload, Mapping):
        return None

    candidates: list[Mapping[str, Any]] = [profile_payload]
    for nested_key in ("result", "user_profile", "profile"):
        nested = profile_payload.get(nested_key)
        if isinstance(nested, Mapping):
            candidates.append(nested)
            for inner_key in ("user_profile", "profile"):
                inner = nested.get(inner_key)
                if isinstance(inner, Mapping):
                    candidates.append(inner)

    effective_today = today or datetime.now(SHANGHAI).date()

    for container in candidates:
        birth_date = _parse_birth_date(container.get("birth"))
        if birth_date is not None:
            age = _age_from_birth_date(birth_date, today=effective_today)
            if age is not None:
                return age

    for container in candidates:
        age = _valid_age(container.get("age"))
        if age is not None:
            return age

    return None


def resolve_age_from_env(*, today: date | None = None) -> int | None:
    """Resolve optional user age from environment configuration without guessing."""
    for env_name in AGE_ENV_VARS:
        raw = (os.getenv(env_name) or "").strip()
        if raw:
            age = _valid_age(raw)
            if age is not None:
                return age

    effective_today = today or datetime.now(SHANGHAI).date()
    for env_name in BIRTHDAY_ENV_VARS:
        raw = (os.getenv(env_name) or "").strip()
        if raw:
            birth_date = _parse_birth_date(raw)
            if birth_date is not None:
                age = _age_from_birth_date(birth_date, today=effective_today)
                if age is not None:
                    return age

    return None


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


def parse_distribution_histogram(raw_distribution: Any) -> dict[int, int] | None:
    """Validate and parse result.sleep_score_user_distribute into {score: count}."""
    if not isinstance(raw_distribution, Mapping) or not raw_distribution:
        return None

    histogram: dict[int, int] = {}
    total = 0
    for raw_key, raw_count in raw_distribution.items():
        bucket_score = _strict_int(raw_key)
        count = _strict_int(raw_count)
        if bucket_score is None or count is None or count < 0:
            return None
        histogram[bucket_score] = histogram.get(bucket_score, 0) + count
        total += count

    if total <= 0:
        return None
    return histogram


def compute_peer_percentage_from_distribution(
    score: int,
    distribution: Mapping[Any, Any],
) -> int | None:
    """Compute floor(count(k < score) * 100 / total) from a score histogram.

    Matches APK 3.62.0 DaySleepReportUtils.computeDaySleepComment strict '<'
    comparison and integer floor truncation.
    """
    if isinstance(score, bool) or not isinstance(score, int):
        return None
    if not (MIN_SCORE <= score <= MAX_SCORE):
        return None

    histogram = parse_distribution_histogram(distribution)
    if histogram is None:
        return None

    total = sum(histogram.values())
    if total <= 0:
        return None
    strictly_less = sum(count for bucket_score, count in histogram.items() if bucket_score < score)
    return (strictly_less * 100) // total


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


def _supports_sign_path(client: Any) -> bool:
    method = getattr(client, "encrypted_post", None)
    if not callable(method):
        return False
    try:
        sig = inspect.signature(method)
    except (TypeError, ValueError):
        return False
    if "sign_path" in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _post_encrypted(
    client: Any,
    path: str,
    payload: dict[str, Any],
    *,
    sign_path: str | None = None,
) -> XiaomiResponse:
    if sign_path is not None and _supports_sign_path(client):
        return client.encrypted_post(path, payload, sign_path=sign_path)
    return client.encrypted_post(path, payload)


def _response_result_or_error(
    response: Any,
    *,
    prefix: str,
) -> tuple[Mapping[str, Any] | None, str | None]:
    status_code = getattr(response, "status_code", None)
    if status_code in (401, 403):
        return None, f"{prefix}_auth_failed"
    if not isinstance(status_code, int) or not (200 <= status_code < 300):
        return None, f"{prefix}_request_failed"

    body = getattr(response, "json_data", None)
    if not isinstance(body, Mapping):
        return None, f"{prefix}_invalid_response"

    code = body.get("code")
    if code not in (None, 0):
        return None, f"{prefix}_request_failed"

    result = body.get("result")
    if not isinstance(result, Mapping):
        return None, f"{prefix}_invalid_response"
    return result, None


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


def _prune_cache(now: float) -> None:
    for key in [k for k, v in _AGE_CACHE.items() if v.expires_at <= now]:
        _AGE_CACHE.pop(key, None)
    for key in [k for k, v in _DISTRIBUTION_CACHE.items() if v.expires_at <= now]:
        _DISTRIBUTION_CACHE.pop(key, None)
    for key in [k for k, v in _COOLDOWN_CACHE.items() if v.expires_at <= now]:
        _COOLDOWN_CACHE.pop(key, None)

    while len(_AGE_CACHE) > _MAX_CACHE_ENTRIES:
        _AGE_CACHE.pop(next(iter(_AGE_CACHE)))
    while len(_DISTRIBUTION_CACHE) > _MAX_CACHE_ENTRIES:
        _DISTRIBUTION_CACHE.pop(next(iter(_DISTRIBUTION_CACHE)))
    while len(_COOLDOWN_CACHE) > _MAX_CACHE_ENTRIES:
        _COOLDOWN_CACHE.pop(next(iter(_COOLDOWN_CACHE)))


def _default_scope_key(region: str, credentials_path: str) -> str:
    digest = hashlib.sha256(f"{region}\0{credentials_path}".encode("utf-8")).hexdigest()[:24]
    return f"default:{digest}"


def _client_scope_key(client: Any) -> str:
    return f"client:{id(client)}"


def _get_cached_age(scope: str, *, today: date, now: float, client: Any | None) -> int | None:
    with _CACHE_LOCK:
        entry = _AGE_CACHE.get(scope)
        if entry is None:
            return None
        if entry.day != today or entry.expires_at <= now or not _entry_matches_client(entry.client_ref, client):
            _AGE_CACHE.pop(scope, None)
            return None
        return entry.age


def _set_cached_age(
    scope: str,
    age: int,
    *,
    today: date,
    now: float,
    ttl_seconds: float,
    client_ref: weakref.ReferenceType[Any] | None,
) -> None:
    with _CACHE_LOCK:
        _prune_cache(now)
        _AGE_CACHE[scope] = _CachedAge(
            age=age,
            day=today,
            expires_at=now + ttl_seconds,
            client_ref=client_ref,
        )


def _get_cached_distribution(
    scope: str,
    age: int,
    *,
    today: date,
    now: float,
    client: Any | None,
) -> dict[int, int] | None:
    with _CACHE_LOCK:
        entry = _DISTRIBUTION_CACHE.get((scope, age))
        if entry is None:
            return None
        if entry.day != today or entry.expires_at <= now or not _entry_matches_client(entry.client_ref, client):
            _DISTRIBUTION_CACHE.pop((scope, age), None)
            return None
        return entry.histogram


def _set_cached_distribution(
    scope: str,
    age: int,
    histogram: dict[int, int],
    *,
    today: date,
    now: float,
    ttl_seconds: float,
    client_ref: weakref.ReferenceType[Any] | None,
) -> None:
    with _CACHE_LOCK:
        _prune_cache(now)
        _DISTRIBUTION_CACHE[(scope, age)] = _CachedDistribution(
            histogram=dict(histogram),
            day=today,
            expires_at=now + ttl_seconds,
            client_ref=client_ref,
        )


def _is_in_cooldown(scope: str, *, now: float, client: Any | None) -> bool:
    with _CACHE_LOCK:
        entry = _COOLDOWN_CACHE.get(scope)
        if entry is None:
            return False
        if entry.expires_at <= now or not _entry_matches_client(entry.client_ref, client):
            _COOLDOWN_CACHE.pop(scope, None)
            return False
        return True


def _record_cooldown(
    scope: str,
    *,
    now: float,
    cooldown_seconds: float,
    client_ref: weakref.ReferenceType[Any] | None,
) -> None:
    if cooldown_seconds <= 0:
        return
    with _CACHE_LOCK:
        _prune_cache(now)
        _COOLDOWN_CACHE[scope] = _CooldownEntry(
            expires_at=now + cooldown_seconds,
            client_ref=client_ref,
        )


def _clear_cooldown(scope: str) -> None:
    with _CACHE_LOCK:
        _COOLDOWN_CACHE.pop(scope, None)


def _fetch_profile_age(
    client: Any,
    *,
    today: date,
    timeout_seconds: float,
) -> tuple[int | None, str | None]:
    try:
        with _scoped_client_timeout(client, timeout_seconds):
            response = _post_encrypted(
                client,
                USER_PROFILE_PATH,
                {},
                sign_path=USER_PROFILE_SIGN_PATH,
            )
    except httpx.TimeoutException:
        return None, "profile_request_timeout"
    except Exception:
        return None, "profile_request_failed"

    result, error = _response_result_or_error(response, prefix="profile")
    if error is not None or result is None:
        return None, error or "profile_request_failed"

    age = parse_age_from_profile(result, today=today)
    if age is None:
        return None, "age_unavailable"
    return age, None


def _fetch_distribution_histogram(
    client: Any,
    *,
    age: int,
    timeout_seconds: float,
) -> tuple[dict[int, int] | None, str | None]:
    try:
        with _scoped_client_timeout(client, timeout_seconds):
            response = _post_encrypted(
                client,
                SLEEP_DISTRIBUTION_PATH,
                {"age": int(age), "type": SLEEP_DISTRIBUTION_TYPE},
            )
    except httpx.TimeoutException:
        return None, "distribution_request_timeout"
    except Exception:
        return None, "distribution_request_failed"

    result, error = _response_result_or_error(response, prefix="distribution")
    if error is not None or result is None:
        return None, error or "distribution_request_failed"

    raw_dist = result.get("sleep_score_user_distribute")
    if raw_dist is None:
        return None, "distribution_invalid_response"
    if isinstance(raw_dist, Mapping) and not raw_dist:
        return None, "empty_distribution"

    histogram = parse_distribution_histogram(raw_dist)
    if histogram is None:
        return None, "distribution_invalid_response"
    return histogram, None


def sleep_peer_percentage(
    score: int,
    *,
    client: XiaomiClientLike | None = None,
    timeout: float | None = None,
    as_of: date | None = None,
    use_cache: bool = True,
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
    failure_cooldown_seconds: float = DEFAULT_FAILURE_COOLDOWN_SECONDS,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Compute the percentage of same-age Xiaomi peers with a strictly lower sleep score.

    Returns a sanitized dict with keys ``percent`` (int | None), ``source`` (str),
    and ``reason`` (str | None). Never exposes credentials, age, birthday, or
    raw upstream error details.
    """
    if isinstance(score, bool) or not isinstance(score, int) or not (MIN_SCORE <= score <= MAX_SCORE):
        return _degraded("invalid_score")

    now_fn = clock or time.monotonic
    now = float(now_fn())
    today = as_of or datetime.now(SHANGHAI).date()
    timeout_seconds = _resolve_timeout_seconds(timeout)
    ttl_seconds = max(0.0, float(cache_ttl_seconds))
    cooldown_seconds = max(0.0, float(failure_cooldown_seconds))

    settings = None
    if client is None:
        try:
            settings = load_settings()
        except Exception:
            return _degraded("credentials_unavailable")
        scope = _default_scope_key(settings.region, str(settings.credentials_file))
        client_ref, cacheable = None, True
    else:
        scope = _client_scope_key(client)
        client_ref, cacheable = _make_client_ref(client)

    effective_use_cache = bool(use_cache and cacheable)

    # 1. Resolve age from optional environment configuration first (no network call).
    env_age = resolve_age_from_env(today=today)
    age: int | None = env_age

    # 2. Check in-memory caches before touching credentials or network.
    if age is None and effective_use_cache:
        age = _get_cached_age(scope, today=today, now=now, client=client)

    if age is not None and effective_use_cache:
        cached_histogram = _get_cached_distribution(
            scope,
            age,
            today=today,
            now=now,
            client=client,
        )
        if cached_histogram is not None:
            percent = compute_peer_percentage_from_distribution(score, cached_histogram)
            if percent is not None:
                return _ok(percent)

    # 3. Respect failure cooldown to avoid hammering upstream on repeated failures.
    if effective_use_cache and _is_in_cooldown(scope, now=now, client=client):
        return _degraded("request_cooldown")

    # 4. Acquire Xiaomi client (reusing injected client or creating a quiet read-only client).
    owned_client: XiaomiHealthClient | None = None
    active_client: Any = client
    if active_client is None:
        assert settings is not None
        try:
            credentials = load_credentials(settings.credentials_file, settings.region)
            owned_client = XiaomiHealthClient(
                settings,
                credentials,
                retry_progress=lambda _message: None,
            )
            active_client = owned_client
        except Exception:
            return _degraded("credentials_unavailable")

    try:
        # 5. Fetch real age from Xiaomi read-only self profile if not already resolved.
        if age is None:
            age, profile_error = _fetch_profile_age(
                active_client,
                today=today,
                timeout_seconds=timeout_seconds,
            )
            if age is None:
                reason = profile_error or "age_unavailable"
                if effective_use_cache and reason != "age_unavailable":
                    _record_cooldown(
                        scope,
                        now=now,
                        cooldown_seconds=cooldown_seconds,
                        client_ref=client_ref,
                    )
                return _degraded(reason)
            if effective_use_cache and ttl_seconds > 0:
                _set_cached_age(
                    scope,
                    age,
                    today=today,
                    now=now,
                    ttl_seconds=ttl_seconds,
                    client_ref=client_ref,
                )

            # Age was just fetched; re-check distribution cache for this age.
            if effective_use_cache:
                cached_histogram = _get_cached_distribution(
                    scope,
                    age,
                    today=today,
                    now=now,
                    client=client,
                )
                if cached_histogram is not None:
                    percent = compute_peer_percentage_from_distribution(score, cached_histogram)
                    if percent is not None:
                        return _ok(percent)

        # 6. Fetch same-age sleep score histogram (read-only).
        histogram, dist_error = _fetch_distribution_histogram(
            active_client,
            age=age,
            timeout_seconds=timeout_seconds,
        )
        if histogram is None:
            reason = dist_error or "distribution_request_failed"
            if effective_use_cache:
                _record_cooldown(
                    scope,
                    now=now,
                    cooldown_seconds=cooldown_seconds,
                    client_ref=client_ref,
                )
            return _degraded(reason)

        if effective_use_cache:
            _clear_cooldown(scope)
            if ttl_seconds > 0:
                _set_cached_distribution(
                    scope,
                    age,
                    histogram,
                    today=today,
                    now=now,
                    ttl_seconds=ttl_seconds,
                    client_ref=client_ref,
                )

        percent = compute_peer_percentage_from_distribution(score, histogram)
        if percent is None:
            return _degraded("empty_distribution")
        return _ok(percent)
    finally:
        if owned_client is not None:
            try:
                owned_client.close()
            except Exception:
                pass

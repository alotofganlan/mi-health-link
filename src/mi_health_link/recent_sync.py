from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Any, Callable

import httpx

from .auto_discovery import (
    AutoDiscoveryRunner,
    DiscoveryError,
    XiaomiAuthExpiredError,
)
from .diet_sync import DietSyncRunner
from .special_health import SPECIAL_KEYS, sync_special_window
from .workout_sync import WorkoutSyncRunner


CheckedRangeCallback = Callable[[str, int, int], None]
ProgressCallback = Callable[[str], None]
SpecialSyncCallback = Callable[..., int]


def get_special_health_keys() -> frozenset[str]:
    return SPECIAL_KEYS


def default_sync_special_window(
    *,
    client: Any,
    store: Any,
    key: str,
    start_time: int,
    end_time: int,
) -> int:
    return int(
        sync_special_window(
            client=client,
            store=store,
            key=key,
            start_time=start_time,
            end_time=end_time,
        )
    )


@dataclass(frozen=True)
class RecentSyncResult:
    health: Any | None
    diet: dict[str, int] | None
    workout: dict[str, int] | None
    start_time: int
    end_time: int
    special: dict[str, int] | None = None
    special_errors: dict[str, str] = field(default_factory=dict)


def _runner_args(client: Any, store: Any, progress: ProgressCallback | None) -> dict:
    args = {"client": client, "store": store}
    if progress is not None:
        args["progress"] = progress
    return args


def run_recent_sync(
    *,
    client: Any,
    store: Any,
    recent_window_seconds: int,
    latest_limit: int = 30,
    selected_keys: set[str] | None = None,
    progress: ProgressCallback | None = None,
    on_checked_range: CheckedRangeCallback | None = None,
    now_seconds: int | None = None,
    health_runner_class: type = AutoDiscoveryRunner,
    diet_runner_class: type = DietSyncRunner,
    workout_runner_class: type = WorkoutSyncRunner,
    special_sync_fn: SpecialSyncCallback | None = None,
) -> RecentSyncResult:
    """Synchronize recent health, workout, diet, and special-endpoint data through one code path."""
    if recent_window_seconds <= 0:
        raise ValueError("recent_window_seconds must be positive")
    if latest_limit <= 0:
        raise ValueError("latest_limit must be positive")

    emit = progress or (lambda _message: None)
    special_keys_all = get_special_health_keys()
    requested = None if selected_keys is None else {
        str(key) for key in selected_keys if str(key)
    }
    health_keys = None
    if requested is not None:
        health_keys = tuple(sorted(requested - {"diet", "workout"} - special_keys_all))
    selected_special = (
        tuple(sorted(special_keys_all))
        if requested is None
        else tuple(sorted(requested & special_keys_all))
    )

    end_time = int(time.time()) if now_seconds is None else int(now_seconds)
    start_time = max(0, end_time - int(recent_window_seconds))

    health_result = None
    if requested is None or health_keys:
        sync_args = {
            "selected_keys": health_keys,
            "recent_window_seconds": recent_window_seconds,
            "on_checked_range": on_checked_range,
        }
        if latest_limit != 30:
            sync_args["latest_limit"] = latest_limit
        health_result = health_runner_class(
            **_runner_args(client, store, progress)
        ).sync_recent(**sync_args)

    workout_result = None
    if requested is None or "workout" in requested:
        workout_result = workout_runner_class(
            **_runner_args(client, store, progress)
        ).sync_window(start_time=start_time, end_time=end_time)
        if on_checked_range is not None:
            on_checked_range("workout", start_time, end_time)

    diet_result = None
    if requested is None or "diet" in requested:
        diet_result = diet_runner_class(
            **_runner_args(client, store, progress)
        ).sync_window(start_time=start_time, end_time=end_time)
        if on_checked_range is not None:
            on_checked_range("diet", start_time, end_time)

    special_result: dict[str, int] | None = None
    special_errors: dict[str, str] = {}
    if selected_special:
        sync_special = special_sync_fn or default_sync_special_window
        special_result = {}
        for index, key in enumerate(selected_special, start=1):
            emit(f"[special {index}/{len(selected_special)}] starting {key}")
            try:
                count = int(
                    sync_special(
                        client=client,
                        store=store,
                        key=key,
                        start_time=start_time,
                        end_time=end_time,
                    )
                )
            except XiaomiAuthExpiredError:
                raise
            except Exception as exc:
                if requested is not None:
                    if isinstance(exc, httpx.TransportError):
                        raise DiscoveryError(
                            f"special {key}: {type(exc).__name__}: {exc}"
                        ) from exc
                    raise
                special_errors[key] = f"{type(exc).__name__}: {exc}"
                emit(
                    f"[special {index}/{len(selected_special)}] failed {key}: "
                    f"{type(exc).__name__}: {exc}; continuing"
                )
                continue
            special_result[key] = count
            if on_checked_range is not None:
                on_checked_range(key, start_time, end_time)
            emit(
                f"[special {index}/{len(selected_special)}] completed {key} "
                f"({count} records)"
            )

    return RecentSyncResult(
        health=health_result,
        diet=diet_result,
        workout=workout_result,
        start_time=start_time,
        end_time=end_time,
        special=special_result,
        special_errors=special_errors,
    )

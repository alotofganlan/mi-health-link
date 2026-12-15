from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
import time
from typing import Any, Protocol

from .auto_discovery import XiaomiAuthExpiredError
from .xiaomi import XiaomiResponse


SOURCE_LIST_PATH = "/app/v1/source/get_source_list"
PRODUCT_CONFIG_PATH = "/app/v1/product/get_config_info"
DEFAULT_PRODUCT_CONFIG_APP_VERSION = "3.62.0"
PRODUCT_CATALOG_CACHE_TTL_SECONDS = 24 * 60 * 60
_MAX_DEVICE_PAGES = 5

# Hardware-exclusive Xiaomi metrics mapped to Xiaomi Cloud's live
# `product/get_config_info` feature flags. Because the catalog is fetched
# dynamically from Xiaomi Cloud (cached 24h), newly released Xiaomi bands and
# watches are recognized automatically without maintaining hardcoded model lists.
HARDWARE_FEATURE_GATED_KEYS: dict[str, frozenset[str]] = {
    "mc_ecg": frozenset({"electrocardiogram", "ecg"}),
    "mc_blood_pressure": frozenset({"blood_pressure"}),
    "temperature_trend": frozenset({"temperature"}),
    "temperature_characteristic": frozenset({"temperature"}),
    "single_temperature": frozenset({"temperature"}),
    "running_ability_index": frozenset({"running_index"}),
    "grade_prediction": frozenset({"running_index"}),
    "pai": frozenset({"pai"}),
    "body_momentum": frozenset({"sleep_rhythm"}),
    "light_sensitivity_value": frozenset({"sleep_rhythm"}),
    "sleep_wake_circle": frozenset({"sleep_rhythm"}),
    "sleep_diary": frozenset({"sleep_rhythm"}),
}


class CapabilityClientLike(Protocol):
    def encrypted_post(self, path: str, payload: dict[str, Any]) -> XiaomiResponse: ...


@dataclass(frozen=True)
class HardwareCapabilityDecision:
    excluded_keys: frozenset[str]
    bound_models: tuple[str, ...]
    active_features: frozenset[str]
    reason: str


@dataclass(frozen=True)
class _CachedFeatureCatalog:
    features_by_model: dict[str, frozenset[str]]
    expires_at: float


_CATALOG_LOCK = Lock()
_CATALOG_CACHE: dict[str, _CachedFeatureCatalog] = {}


def clear_product_catalog_cache() -> None:
    """Clear the in-memory Xiaomi product-capability cache."""
    with _CATALOG_LOCK:
        _CATALOG_CACHE.clear()


def _ok_result(response: XiaomiResponse, *, operation: str) -> dict[str, Any] | None:
    if response.status_code == 401:
        raise XiaomiAuthExpiredError(
            f"xiaomi_auth_expired: Xiaomi Cloud session expired during {operation}"
        )
    if not (200 <= response.status_code < 300):
        return None
    body = response.json_data
    if not isinstance(body, dict):
        return None
    if body.get("code") not in (None, 0):
        return None
    result = body.get("result")
    return result if isinstance(result, dict) else None


def fetch_bound_device_models(
    client: CapabilityClientLike,
) -> tuple[set[str], dict[str, str]]:
    """Fetch non-sensitive bound wearable model IDs (and sid->model map).

    Sensitive fields returned by Xiaomi (such as MAC, SN, token, encrypt_key,
    beaconkey, identifier, detail) are never stored or returned.
    """
    models: set[str] = set()
    sid_to_model: dict[str, str] = {}
    page_start: str | None = None
    seen_cursors: set[str] = set()

    for _ in range(_MAX_DEVICE_PAGES):
        payload: dict[str, Any] = {"page_size": 50, "status": 1}
        if page_start:
            payload["page_start"] = page_start
        response = client.encrypted_post(SOURCE_LIST_PATH, payload)
        result = _ok_result(response, operation="bound device list")
        if result is None:
            break

        items = result.get("list")
        if not isinstance(items, list):
            break
        for item in items:
            if not isinstance(item, dict):
                continue
            model = item.get("model")
            if isinstance(model, str) and model.strip():
                clean_model = model.strip()
                models.add(clean_model)
                sid = item.get("sid")
                if sid is not None and str(sid).strip():
                    sid_to_model[str(sid).strip()] = clean_model

        if not result.get("has_more"):
            break
        next_cursor = result.get("next_key") or result.get("page_start")
        if not next_cursor or str(next_cursor) in seen_cursors:
            break
        page_start = str(next_cursor)
        seen_cursors.add(page_start)

    return models, sid_to_model


def fetch_product_feature_catalog(
    client: CapabilityClientLike,
    *,
    now_monotonic: float | None = None,
    cache_ttl_seconds: float = PRODUCT_CATALOG_CACHE_TTL_SECONDS,
) -> dict[str, frozenset[str]]:
    """Fetch live model -> feature-set mapping from Xiaomi Cloud (24h cached)."""
    scope = str(getattr(client, "base_url", "default"))
    current = time.monotonic() if now_monotonic is None else float(now_monotonic)
    if cache_ttl_seconds > 0:
        with _CATALOG_LOCK:
            cached = _CATALOG_CACHE.get(scope)
            if cached is not None and cached.expires_at > current:
                return dict(cached.features_by_model)

    response = client.encrypted_post(
        PRODUCT_CONFIG_PATH,
        {
            "app_platform": 0,
            "app_version": DEFAULT_PRODUCT_CONFIG_APP_VERSION,
            "last_modify_time": 0,
        },
    )
    result = _ok_result(response, operation="product capability catalog")
    if result is None:
        return {}

    products = result.get("list")
    if not isinstance(products, list):
        return {}

    catalog: dict[str, frozenset[str]] = {}
    for product in products:
        if not isinstance(product, dict):
            continue
        model = product.get("model")
        features = product.get("feature")
        if isinstance(model, str) and model.strip():
            clean_features = (
                frozenset(
                    str(feat).strip()
                    for feat in features
                    if isinstance(feat, str) and feat.strip()
                )
                if isinstance(features, list)
                else frozenset()
            )
            catalog[model.strip()] = clean_features

    if catalog and cache_ttl_seconds > 0:
        with _CATALOG_LOCK:
            _CATALOG_CACHE[scope] = _CachedFeatureCatalog(
                features_by_model=dict(catalog),
                expires_at=current + cache_ttl_seconds,
            )
    return catalog


def evaluate_hardware_capability_exclusions(
    *,
    client: CapabilityClientLike,
    now_monotonic: float | None = None,
    cache_ttl_seconds: float = PRODUCT_CATALOG_CACHE_TTL_SECONDS,
) -> HardwareCapabilityDecision:
    """Compute hardware-exclusive metrics unsupported by all bound wearables.

    Fail-open for regular metrics: if bound devices or the cloud catalog cannot
    be resolved, or if any bound wearable model is absent from the catalog, no
    regular metrics are excluded so newly launched uncataloged devices never
    lose data.
    """
    bound_models, _ = fetch_bound_device_models(client)
    if not bound_models:
        return HardwareCapabilityDecision(
            excluded_keys=frozenset(),
            bound_models=(),
            active_features=frozenset(),
            reason="no_bound_devices",
        )

    catalog = fetch_product_feature_catalog(
        client,
        now_monotonic=now_monotonic,
        cache_ttl_seconds=cache_ttl_seconds,
    )
    if not catalog:
        return HardwareCapabilityDecision(
            excluded_keys=frozenset(),
            bound_models=tuple(sorted(bound_models)),
            active_features=frozenset(),
            reason="catalog_unavailable",
        )

    unknown_models = [model for model in bound_models if model not in catalog]
    if unknown_models:
        return HardwareCapabilityDecision(
            excluded_keys=frozenset(),
            bound_models=tuple(sorted(bound_models)),
            active_features=frozenset(),
            reason="uncataloged_bound_model",
        )

    union_features: set[str] = set()
    for model in bound_models:
        union_features.update(catalog[model])
    frozen_features = frozenset(union_features)

    excluded = frozenset(
        key
        for key, required_features in HARDWARE_FEATURE_GATED_KEYS.items()
        if required_features.isdisjoint(frozen_features)
    )
    return HardwareCapabilityDecision(
        excluded_keys=excluded,
        bound_models=tuple(sorted(bound_models)),
        active_features=frozen_features,
        reason="evaluated",
    )


def format_device_capability_guidance(
    decision: HardwareCapabilityDecision,
    *,
    apk_configured: bool = False,
) -> list[str]:
    """Build non-PII CLI status lines; only mention optional APK for temperature-capable devices."""
    if decision.reason != "evaluated" or not decision.bound_models:
        return []

    lines = [
        "Detected bound Xiaomi wearables: " + ", ".join(decision.bound_models),
    ]
    if decision.excluded_keys:
        lines.append(
            "Auto-skipped unsupported hardware metrics: "
            + ", ".join(sorted(decision.excluded_keys))
        )
    if "temperature" in decision.active_features and not apk_configured:
        lines.append(
            "Skin-temperature wearable detected: daily temperature trends and calendar "
            "cycle prediction work out of the box. If you also want ovulation predictions "
            "to match Xiaomi Fitness's native skin-temperature model 1:1, optionally set "
            "MI_HEALTH_MENSTRUAL_APK to your own Xiaomi Fitness APK and install "
            "mi-health-link[menstrual-replay]."
        )
    return lines

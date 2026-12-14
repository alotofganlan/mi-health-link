from __future__ import annotations

from typing import Any, Literal

from .mcp_health_data import NormalizedHealthReader
from .postgres_reader import PostgresHealthReader
from .postgres_store import PostgresStore
from .postgres_wake_store import PostgresWakeStore
from .temperature_store import TemperatureAwareStore
from .wake_store import WakeStore


StorageBackend = Literal["postgres", "supabase"]
SUPPORTED_STORAGE_BACKENDS = frozenset({"auto", "postgres", "supabase"})


def normalize_storage_backend(value: str | None) -> str:
    raw = (value or "auto").strip().lower() or "auto"
    if raw in {"postgresql", "pg"}:
        return "postgres"
    if raw not in SUPPORTED_STORAGE_BACKENDS:
        raise ValueError(
            f"Unsupported STORAGE_BACKEND: {value!r} "
            "(expected 'auto', 'postgres', or 'supabase')"
        )
    return raw


def resolve_storage_backend(
    settings: Any,
    *,
    fallback_supabase_url: str | None = None,
) -> StorageBackend | None:
    backend = normalize_storage_backend(getattr(settings, "storage_backend", "auto"))
    database_url = (getattr(settings, "database_url", None) or "").strip() or None
    supabase_url = (
        getattr(settings, "supabase_url", None) or fallback_supabase_url or ""
    ).strip().rstrip("/") or None
    supabase_key = (
        getattr(settings, "supabase_service_role_key", None) or ""
    ).strip() or None
    has_supabase = bool(supabase_url and supabase_key)
    has_postgres = bool(database_url)

    if backend == "postgres":
        if not has_postgres:
            raise ValueError(
                "DATABASE_URL is required when STORAGE_BACKEND=postgres"
            )
        return "postgres"

    if backend == "supabase":
        return "supabase" if has_supabase else None

    # Default 'auto' preserves existing Supabase deployments while enabling
    # Supabase-free PostgreSQL deployments whenever only DATABASE_URL is set.
    if has_supabase:
        return "supabase"
    if has_postgres:
        return "postgres"
    return None


def build_sync_store(
    settings: Any,
    *,
    supabase_cls: type = TemperatureAwareStore,
) -> Any | None:
    backend = resolve_storage_backend(settings)
    if backend == "postgres":
        return PostgresStore(dsn=str(settings.database_url))
    if backend == "supabase":
        return supabase_cls(
            url=settings.supabase_url,
            service_role_key=settings.supabase_service_role_key,
        )
    return None


def build_health_reader(
    settings: Any,
    *,
    fallback_supabase_url: str | None = None,
    supabase_cls: type = NormalizedHealthReader,
) -> Any | None:
    backend = resolve_storage_backend(
        settings,
        fallback_supabase_url=fallback_supabase_url,
    )
    if backend == "postgres":
        return PostgresHealthReader(dsn=str(settings.database_url))
    if backend == "supabase":
        url = (
            getattr(settings, "supabase_url", None) or fallback_supabase_url or ""
        ).rstrip("/")
        return supabase_cls(url, settings.supabase_service_role_key)
    return None


def build_wake_store(
    settings: Any,
    *,
    fallback_supabase_url: str | None = None,
    supabase_cls: type = WakeStore,
) -> Any | None:
    backend = resolve_storage_backend(
        settings,
        fallback_supabase_url=fallback_supabase_url,
    )
    if backend == "postgres":
        return PostgresWakeStore(dsn=str(settings.database_url))
    if backend == "supabase":
        url = (
            getattr(settings, "supabase_url", None) or fallback_supabase_url or ""
        ).rstrip("/")
        return supabase_cls(url, settings.supabase_service_role_key)
    return None

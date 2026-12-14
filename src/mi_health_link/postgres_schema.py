from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Any
from uuid import UUID


# Table metadata shared across PostgresStore, PostgresHealthReader,
# PostgresWakeStore, and the read-only Supabase-to-PostgreSQL migration tool.
ALL_TABLES: tuple[str, ...] = (
    "raw_records",
    "health_records",
    "heart_rate_samples",
    "spo2_samples",
    "intensity_samples",
    "body_measurements",
    "menstrual_records",
    "sleep_sessions",
    "sleep_stages",
    "workouts",
    "xiaomi_sync_state",
    "xiaomi_sync_jobs",
    "glucose_samples",
    "xiaomi_coverage_ranges",
    "diet_meals",
    "diet_food_items",
    "device_presence",
    "wake_report_deliveries",
    "device_wake_state",
    "morning_context_snapshots",
)

IDENTITY_TABLES: frozenset[str] = frozenset({
    "raw_records",
    "health_records",
    "heart_rate_samples",
    "spo2_samples",
    "intensity_samples",
    "body_measurements",
    "menstrual_records",
    "sleep_sessions",
    "sleep_stages",
    "workouts",
    "glucose_samples",
    "diet_meals",
    "diet_food_items",
    "device_presence",
})

TABLE_JSONB_COLUMNS: dict[str, frozenset[str]] = {
    "raw_records": frozenset({"payload"}),
    "health_records": frozenset({"value", "metrics"}),
    "heart_rate_samples": frozenset({"raw"}),
    "spo2_samples": frozenset({"raw"}),
    "intensity_samples": frozenset(),
    "body_measurements": frozenset({"raw"}),
    "menstrual_records": frozenset({"value", "raw"}),
    "sleep_sessions": frozenset({"raw"}),
    "sleep_stages": frozenset({"raw"}),
    "workouts": frozenset({"route", "raw"}),
    "xiaomi_sync_state": frozenset({"source_check_detail"}),
    "xiaomi_sync_jobs": frozenset({"result"}),
    "glucose_samples": frozenset(),
    "xiaomi_coverage_ranges": frozenset(),
    "diet_meals": frozenset({"raw"}),
    "diet_food_items": frozenset({"raw"}),
    "device_presence": frozenset(),
    "wake_report_deliveries": frozenset({"sleep_snapshot"}),
    "device_wake_state": frozenset(),
    "morning_context_snapshots": frozenset({"source_versions", "payload"}),
}

TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "raw_records": (
        "id",
        "source",
        "record_type",
        "source_record_id",
        "measured_at",
        "payload",
        "fetched_at",
    ),
    "health_records": (
        "id",
        "source",
        "key",
        "source_record_id",
        "measured_at",
        "source_updated_at",
        "sid",
        "zone_name",
        "zone_offset",
        "value",
        "metrics",
        "created_at",
        "updated_at",
    ),
    "heart_rate_samples": (
        "id",
        "source",
        "measured_at",
        "bpm",
        "source_record_id",
        "raw",
        "created_at",
    ),
    "spo2_samples": (
        "id",
        "source",
        "measured_at",
        "percent",
        "source_record_id",
        "raw",
        "created_at",
    ),
    "intensity_samples": (
        "id",
        "source",
        "source_record_id",
        "measured_at",
        "zone_name",
        "zone_offset",
        "source_updated_at",
        "raw_record_id",
        "created_at",
    ),
    "body_measurements": (
        "id",
        "source",
        "source_record_id",
        "measured_at",
        "height_cm",
        "weight_kg",
        "bmi",
        "body_fat_pct",
        "muscle_mass_kg",
        "bone_mass_kg",
        "body_water_pct",
        "basal_metabolism_kcal",
        "body_temperature_c",
        "skin_temperature_c",
        "raw",
        "created_at",
    ),
    "menstrual_records": (
        "id",
        "source",
        "source_record_id",
        "record_type",
        "start_at",
        "end_at",
        "value",
        "raw",
        "created_at",
    ),
    "sleep_sessions": (
        "id",
        "source",
        "source_record_id",
        "start_at",
        "end_at",
        "score",
        "avg_hr",
        "avg_spo2",
        "avg_hrv_ms",
        "raw",
        "created_at",
        "updated_at",
    ),
    "sleep_stages": (
        "id",
        "sleep_session_id",
        "stage",
        "start_at",
        "end_at",
        "raw",
        "created_at",
    ),
    "workouts": (
        "id",
        "source",
        "source_record_id",
        "activity_type",
        "start_at",
        "end_at",
        "duration_s",
        "distance_m",
        "calories_kcal",
        "avg_hr",
        "max_hr",
        "min_hr",
        "steps",
        "vo2_max",
        "training_load",
        "recovery_min",
        "route",
        "raw",
        "created_at",
        "updated_at",
    ),
    "xiaomi_sync_state": (
        "source",
        "key",
        "discovered",
        "initial_backfill_complete",
        "next_start_time",
        "source_checked_at",
        "source_check_status",
        "source_latest_at",
        "next_recheck_at",
        "empty_check_count",
        "source_check_detail",
        "created_at",
        "updated_at",
    ),
    "xiaomi_sync_jobs": (
        "job_id",
        "metric",
        "status",
        "created_at",
        "started_at",
        "completed_at",
        "result",
        "error",
        "updated_at",
    ),
    "glucose_samples": (
        "id",
        "source",
        "source_record_id",
        "measured_at",
        "glucose_mg_dl",
        "glucose_mmol_l",
        "direction",
        "created_at",
    ),
    "xiaomi_coverage_ranges": (
        "source",
        "key",
        "range_start",
        "range_end",
        "checked_at",
        "status",
    ),
    "diet_meals": (
        "id",
        "source",
        "source_meal_id",
        "meal_date",
        "dining",
        "meal_type",
        "recorded_at",
        "total_calorie_kcal",
        "total_protein_g",
        "total_carbohydrate_g",
        "total_fat_g",
        "raw",
        "created_at",
        "updated_at",
    ),
    "diet_food_items": (
        "id",
        "diet_meal_id",
        "source",
        "source_item_id",
        "item_index",
        "food_id",
        "name",
        "quantity",
        "unit",
        "calorie_kcal",
        "protein_g",
        "carbohydrate_g",
        "fat_g",
        "dietary_fiber_g",
        "minerals",
        "vitamins",
        "health_light",
        "image_url",
        "raw",
        "created_at",
        "updated_at",
    ),
    "device_presence": (
        "id",
        "observed_at",
        "device",
        "event",
        "latitude",
        "longitude",
        "accuracy",
        "city",
        "district",
        "region",
        "country",
        "source",
        "created_at",
    ),
    "wake_report_deliveries": (
        "id",
        "report_date",
        "device",
        "sleep_source_record_id",
        "sleep_fingerprint",
        "report_kind",
        "includes_yesterday_health",
        "sleep_snapshot",
        "presence_id",
        "status",
        "claimed_at",
        "triggered_at",
        "created_at",
    ),
    "device_wake_state": (
        "device",
        "last_unlock_at",
        "source",
        "updated_at",
    ),
    "morning_context_snapshots": (
        "report_id",
        "schema_version",
        "source_versions",
        "payload",
        "snapshot_mode",
        "generated_at",
    ),
}

TABLE_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "raw_records": ("id",),
    "health_records": ("id",),
    "heart_rate_samples": ("id",),
    "spo2_samples": ("id",),
    "intensity_samples": ("id",),
    "body_measurements": ("id",),
    "menstrual_records": ("id",),
    "sleep_sessions": ("id",),
    "sleep_stages": ("id",),
    "workouts": ("id",),
    "xiaomi_sync_state": ("source", "key"),
    "xiaomi_sync_jobs": ("job_id",),
    "glucose_samples": ("id",),
    "xiaomi_coverage_ranges": ("source", "key", "range_start", "range_end"),
    "diet_meals": ("id",),
    "diet_food_items": ("id",),
    "device_presence": ("id",),
    "wake_report_deliveries": ("id",),
    "device_wake_state": ("device",),
    "morning_context_snapshots": ("report_id",),
}

TABLE_TIME_COLUMNS: dict[str, str | None] = {
    "raw_records": "fetched_at",
    "health_records": "measured_at",
    "heart_rate_samples": "measured_at",
    "spo2_samples": "measured_at",
    "intensity_samples": "measured_at",
    "body_measurements": "measured_at",
    "menstrual_records": "start_at",
    "sleep_sessions": "start_at",
    "sleep_stages": "start_at",
    "workouts": "start_at",
    "xiaomi_sync_state": "updated_at",
    "xiaomi_sync_jobs": "created_at",
    "glucose_samples": "measured_at",
    "xiaomi_coverage_ranges": "range_start",
    "diet_meals": "recorded_at",
    "diet_food_items": "created_at",
    "device_presence": "observed_at",
    "wake_report_deliveries": "claimed_at",
    "device_wake_state": "last_unlock_at",
    "morning_context_snapshots": "generated_at",
}


def import_psycopg() -> tuple[Any, Any, Any, Any]:
    """Import psycopg lazily with a clear actionable error when absent."""
    try:
        import psycopg
        from psycopg import sql
        from psycopg.rows import dict_row
        from psycopg.types.json import Jsonb
    except ImportError as exc:
        raise RuntimeError(
            "PostgreSQL backend requires psycopg. Install it with "
            "`pip install -e .` or `pip install 'psycopg[binary]>=3.2,<4'`."
        ) from exc
    return psycopg, sql, dict_row, Jsonb


def connect_postgres(dsn: str):
    psycopg, _, dict_row, _ = import_psycopg()
    return psycopg.connect(dsn, row_factory=dict_row, connect_timeout=15)


def load_postgres_bootstrap_sql() -> str:
    """Load the bundled standalone PostgreSQL schema SQL."""
    resource = files("mi_health_link").joinpath("static/postgres_bootstrap.sql")
    if resource.is_file():
        return resource.read_text(encoding="utf-8")
    repo_fallback = (
        Path(__file__).resolve().parents[2]
        / "migrations"
        / "00000000_postgres_bootstrap.sql"
    )
    if repo_fallback.is_file():
        return repo_fallback.read_text(encoding="utf-8")
    raise FileNotFoundError("Could not locate postgres_bootstrap.sql")


def init_postgres_schema(dsn: str) -> None:
    """Apply the standalone PostgreSQL bootstrap schema idempotently."""
    schema_sql = load_postgres_bootstrap_sql()
    with connect_postgres(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(schema_sql)
        conn.commit()


def serialize_pg_value(value: Any) -> Any:
    """Normalize PostgreSQL native Python types to PostgREST-compatible JSON values."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, UUID):
        return str(value)
    return value


def serialize_pg_row(row: dict[str, Any]) -> dict[str, Any]:
    return {key: serialize_pg_value(val) for key, val in row.items()}


def validate_table_and_columns(table: str, columns: tuple[str, ...] | list[str]) -> None:
    allowed = TABLE_COLUMNS.get(table)
    if allowed is None:
        raise ValueError(f"Unsupported PostgreSQL table: {table}")
    allowed_set = set(allowed)
    invalid = [col for col in columns if col not in allowed_set]
    if invalid:
        raise ValueError(f"Unsupported column(s) for {table}: {', '.join(invalid)}")

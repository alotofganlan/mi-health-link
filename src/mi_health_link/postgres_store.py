from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .parsers import parse_sleep_entry
from .postgres_schema import (
    TABLE_JSONB_COLUMNS,
    connect_postgres,
    import_psycopg,
    serialize_pg_row,
    validate_table_and_columns,
)
from .supabase_store import (
    _deduplicate_upsert_bodies,
    _normalized_metadata,
    _normalized_record_id,
    _sleep_day,
    _sleep_source_kind,
    stable_source_record_id,
)
from .sync_store import VERIFIED_BOOTSTRAP_KEYS
from .temperature_store import TemperatureAwareStore


_RECORD_MAPPER = TemperatureAwareStore(url="", service_role_key="")

_CGM_STATE_SOURCE = "nightscout_to_xiaomi"
_CGM_STATE_KEY = "blood_sugar"


@dataclass
class PostgresStore:
    """Self-hosted PostgreSQL store implementing the full sync and raw/normalized contract."""

    dsn: str

    def _connect(self):
        return connect_postgres(self.dsn)

    @staticmethod
    def _wrap_param(table: str, column: str, value: Any, jsonb_cls: Any) -> Any:
        if value is None:
            return None
        if column in TABLE_JSONB_COLUMNS.get(table, ()):
            return jsonb_cls(value)
        return value

    def _upsert_table_with_conn(
        self,
        conn: Any,
        *,
        table: str,
        body: Any,
        on_conflict: str,
        return_representation: bool = False,
    ) -> list[dict[str, Any]]:
        _, sql, _, Jsonb = import_psycopg()
        rows = [body] if isinstance(body, dict) else list(body)
        if not rows:
            return []

        deduped = _deduplicate_upsert_bodies(on_conflict, rows)
        conflict_cols = [col.strip() for col in on_conflict.split(",") if col.strip()]
        if not conflict_cols:
            raise ValueError("on_conflict must specify at least one column")

        # Collect union of columns across batch while preserving insertion order.
        columns: list[str] = []
        seen_cols: set[str] = set()
        for row in deduped:
            for col in row:
                if col not in seen_cols:
                    seen_cols.add(col)
                    columns.append(col)

        validate_table_and_columns(table, columns)
        validate_table_and_columns(table, conflict_cols)

        update_cols = [col for col in columns if col not in set(conflict_cols)]
        if update_cols:
            conflict_action = sql.SQL("DO UPDATE SET {}").format(
                sql.SQL(", ").join(
                    sql.SQL("{} = EXCLUDED.{}").format(
                        sql.Identifier(col),
                        sql.Identifier(col),
                    )
                    for col in update_cols
                )
            )
        elif return_representation:
            first_conflict = sql.Identifier(conflict_cols[0])
            conflict_action = sql.SQL("DO UPDATE SET {} = EXCLUDED.{}").format(
                first_conflict,
                first_conflict,
            )
        else:
            conflict_action = sql.SQL("DO NOTHING")

        stmt = sql.SQL(
            "INSERT INTO public.{table} ({cols}) VALUES ({placeholders}) "
            "ON CONFLICT ({conflict}) {action}{returning}"
        ).format(
            table=sql.Identifier(table),
            cols=sql.SQL(", ").join(sql.Identifier(col) for col in columns),
            placeholders=sql.SQL(", ").join(sql.Placeholder() for _ in columns),
            conflict=sql.SQL(", ").join(sql.Identifier(col) for col in conflict_cols),
            action=conflict_action,
            returning=sql.SQL(" RETURNING *") if return_representation else sql.SQL(""),
        )

        results: list[dict[str, Any]] = []
        with conn.cursor() as cur:
            for row in deduped:
                params = [
                    self._wrap_param(table, col, row.get(col), Jsonb)
                    for col in columns
                ]
                cur.execute(stmt, params)
                if return_representation:
                    fetched = cur.fetchall()
                    results.extend(serialize_pg_row(dict(item)) for item in fetched)
        return results

    def _upsert_table(
        self,
        *,
        table: str,
        body: Any,
        on_conflict: str,
        return_representation: bool = False,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = self._upsert_table_with_conn(
                conn,
                table=table,
                body=body,
                on_conflict=on_conflict,
                return_representation=return_representation,
            )
            conn.commit()
        return rows

    def _delete_table(self, *, table: str, params: dict[str, str]) -> None:
        _, sql, _, _ = import_psycopg()
        validate_table_and_columns(table, list(params.keys()))
        if not params:
            raise ValueError("Refusing unfiltered delete")
        clauses = []
        values: list[Any] = []
        for col, expr in params.items():
            text = str(expr)
            if not text.startswith("eq."):
                raise ValueError(f"Unsupported delete filter expression: {expr!r}")
            clauses.append(sql.SQL("{} = %s").format(sql.Identifier(col)))
            values.append(text[3:])
        stmt = sql.SQL("DELETE FROM public.{table} WHERE {where}").format(
            table=sql.Identifier(table),
            where=sql.SQL(" AND ").join(clauses),
        )
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(stmt, values)
            conn.commit()

    def _load_sync_keys(self, field: str) -> set[str]:
        if field not in {"discovered", "initial_backfill_complete"}:
            raise ValueError(f"Unsupported sync state flag: {field}")
        _, sql, _, _ = import_psycopg()
        stmt = sql.SQL(
            "SELECT key FROM public.xiaomi_sync_state "
            "WHERE source = %s AND {} = true"
        ).format(sql.Identifier(field))
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(stmt, ("xiaomi",))
                rows = cur.fetchall()
        return {str(row["key"]) for row in rows if row.get("key")}

    def _update_sync_state(self, key: str, *, source: str = "xiaomi", **fields: Any) -> str:
        _, sql, _, Jsonb = import_psycopg()
        clean_fields = dict(fields)
        clean_fields["updated_at"] = datetime.now(timezone.utc).isoformat()
        all_cols = ["source", "key", *clean_fields.keys()]
        validate_table_and_columns("xiaomi_sync_state", all_cols)

        values = [
            source,
            key,
            *(
                self._wrap_param("xiaomi_sync_state", col, val, Jsonb)
                for col, val in clean_fields.items()
            ),
        ]
        stmt = sql.SQL(
            "INSERT INTO public.xiaomi_sync_state ({cols}) VALUES ({placeholders}) "
            "ON CONFLICT (source, key) DO UPDATE SET {updates}"
        ).format(
            cols=sql.SQL(", ").join(sql.Identifier(col) for col in all_cols),
            placeholders=sql.SQL(", ").join(sql.Placeholder() for _ in all_cols),
            updates=sql.SQL(", ").join(
                sql.SQL("{} = EXCLUDED.{}").format(
                    sql.Identifier(col),
                    sql.Identifier(col),
                )
                for col in clean_fields
            ),
        )
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(stmt, values)
            conn.commit()
        return key

    def load_observed_keys(self) -> set[str]:
        return set(VERIFIED_BOOTSTRAP_KEYS)

    def load_discovered_keys(self) -> set[str]:
        return self._load_sync_keys("discovered")

    def load_backfilled_keys(self) -> set[str]:
        return self._load_sync_keys("initial_backfill_complete")

    def load_backfill_progress(self, key: str) -> int | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT next_start_time FROM public.xiaomi_sync_state "
                    "WHERE source = %s AND key = %s LIMIT 1",
                    ("xiaomi", key),
                )
                row = cur.fetchone()
        if not row:
            return None
        value = row.get("next_start_time")
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    def remember_discovered_key(self, key: str) -> str:
        return self._update_sync_state(key, discovered=True)

    def remember_backfilled_key(self, key: str) -> str:
        return self._update_sync_state(key, initial_backfill_complete=True)

    def remember_backfill_progress(self, key: str, next_start_time: int) -> str:
        return self._update_sync_state(key, next_start_time=int(next_start_time))

    def remember_source_check(
        self,
        key: str,
        *,
        checked_at: str,
        status: str,
        source_latest_at: str | None,
        next_recheck_at: str | None,
        empty_check_count: int,
    ) -> str:
        return self._update_sync_state(
            key,
            source_checked_at=checked_at,
            source_check_status=status,
            source_latest_at=source_latest_at,
            next_recheck_at=next_recheck_at,
            empty_check_count=max(0, int(empty_check_count)),
        )

    def load_source_check(self, key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT source_checked_at, source_check_status, source_latest_at, "
                    "next_recheck_at, empty_check_count "
                    "FROM public.xiaomi_sync_state "
                    "WHERE source = %s AND key = %s LIMIT 1",
                    ("xiaomi", key),
                )
                row = cur.fetchone()
        if not row:
            return None
        serialized = serialize_pg_row(dict(row))
        return {
            "source_checked_at": serialized.get("source_checked_at"),
            "source_check_status": serialized.get("source_check_status"),
            "source_latest_at": serialized.get("source_latest_at"),
            "next_recheck_at": serialized.get("next_recheck_at"),
            "empty_check_count": int(serialized.get("empty_check_count") or 0),
        }

    def _write_for_record(
        self,
        record: dict[str, Any],
    ) -> tuple[str, str, dict[str, Any]] | None:
        return _RECORD_MAPPER._write_for_record(record)

    @staticmethod
    def _sum_numeric(rows: list[dict[str, Any]], field: str) -> int | float | None:
        values = [
            row.get(field)
            for row in rows
            if isinstance(row.get(field), (int, float))
            and not isinstance(row.get(field), bool)
        ]
        if not values:
            return None
        total = sum(values)
        if all(isinstance(value, int) for value in values):
            return int(total)
        return round(float(total), 6)

    def upsert_diet_records(self, records: list[dict[str, Any]]) -> int:
        """Persist normalized per-food rows into diet_meals and diet_food_items."""
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in records:
            if not isinstance(row, dict):
                continue
            source_meal_id = row.get("source_meal_id")
            if source_meal_id in (None, ""):
                continue
            groups.setdefault(str(source_meal_id), []).append(row)

        handled = 0
        with self._connect() as conn:
            for source_meal_id, rows in groups.items():
                first = rows[0]
                now_iso = datetime.now(timezone.utc).isoformat()
                meal_rows = self._upsert_table_with_conn(
                    conn,
                    table="diet_meals",
                    on_conflict="source,source_meal_id",
                    return_representation=True,
                    body={
                        "source": "xiaomi",
                        "source_meal_id": source_meal_id,
                        "meal_date": first.get("meal_date"),
                        "dining": first.get("dining"),
                        "meal_type": first.get("meal_type") or "other",
                        "recorded_at": min(
                            (
                                str(row["eaten_at"])
                                for row in rows
                                if row.get("eaten_at") is not None
                            ),
                            default=None,
                        ),
                        "total_calorie_kcal": self._sum_numeric(rows, "calories"),
                        "total_protein_g": self._sum_numeric(rows, "protein"),
                        "total_carbohydrate_g": self._sum_numeric(rows, "carbohydrate"),
                        "total_fat_g": self._sum_numeric(rows, "fat"),
                        "updated_at": now_iso,
                        "raw": {
                            "records": [
                                row.get("raw", {}).get("record")
                                for row in rows
                                if isinstance(row.get("raw"), dict)
                                and isinstance(row["raw"].get("record"), dict)
                            ]
                        },
                    },
                )
                meal_id = int(meal_rows[0]["id"])
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM public.diet_food_items WHERE diet_meal_id = %s",
                        (meal_id,),
                    )
                food_bodies = [
                    {
                        "diet_meal_id": meal_id,
                        "source": "xiaomi",
                        "source_item_id": str(
                            row.get("source_item_id") or row.get("source_record_id")
                        ),
                        "item_index": int(row.get("item_index") or 0),
                        "food_id": (
                            None
                            if row.get("food_id") is None
                            else str(row.get("food_id"))
                        ),
                        "name": row.get("food_item"),
                        "quantity": row.get("amount"),
                        "unit": row.get("amount_unit"),
                        "calorie_kcal": row.get("calories"),
                        "protein_g": row.get("protein"),
                        "carbohydrate_g": row.get("carbohydrate"),
                        "fat_g": row.get("fat"),
                        "dietary_fiber_g": row.get("dietary_fiber"),
                        "minerals": row.get("minerals"),
                        "vitamins": row.get("vitamins"),
                        "health_light": row.get("health_light"),
                        "image_url": row.get("image_url"),
                        "updated_at": now_iso,
                        "raw": (
                            row.get("raw", {}).get("food", {})
                            if isinstance(row.get("raw"), dict)
                            else {}
                        ),
                    }
                    for row in rows
                ]
                if food_bodies:
                    self._upsert_table_with_conn(
                        conn,
                        table="diet_food_items",
                        on_conflict="source,source_item_id,item_index",
                        body=food_bodies,
                    )
                    handled += len(food_bodies)
            conn.commit()
        return handled

    def _upsert_sleep(self, record: dict[str, Any]) -> bool:
        raw_item = record.get("raw_item")
        value = record.get("value")
        day = _sleep_day(record)
        if not isinstance(raw_item, dict) or not isinstance(value, dict) or day is None:
            return False
        if value.get("bedtime") is None or value.get("wake_up_time") is None:
            return False

        source_kind = _sleep_source_kind(record)
        _, _, _, Jsonb = import_psycopg()

        with self._connect() as conn:
            with conn.cursor() as cur:
                if source_kind == "phone":
                    cur.execute(
                        "SELECT id FROM public.sleep_sessions "
                        "WHERE source = 'xiaomi' "
                        "AND raw->>'sleep_day' = %s "
                        "AND raw->>'sleep_source' = 'watch' "
                        "LIMIT 1",
                        (day,),
                    )
                    if cur.fetchone() is not None:
                        return True
                else:
                    cur.execute(
                        "SELECT id FROM public.sleep_sessions "
                        "WHERE source = 'xiaomi' "
                        "AND raw->>'sleep_day' = %s "
                        "AND raw->>'sleep_source' = 'phone'",
                        (day,),
                    )
                    phone_ids = [row["id"] for row in cur.fetchall() if row.get("id") is not None]
                    for phone_id in phone_ids:
                        cur.execute(
                            "DELETE FROM public.sleep_stages WHERE sleep_session_id = %s",
                            (phone_id,),
                        )
                        cur.execute(
                            "DELETE FROM public.sleep_sessions WHERE id = %s",
                            (phone_id,),
                        )

            parsed = parse_sleep_entry(raw_item)
            metrics = record.get("metrics") if isinstance(record.get("metrics"), dict) else {}
            rows = self._upsert_table_with_conn(
                conn,
                table="sleep_sessions",
                on_conflict="source,source_record_id",
                return_representation=True,
                body={
                    "source": "xiaomi",
                    "source_record_id": _normalized_record_id(record),
                    "start_at": parsed.start_at,
                    "end_at": parsed.end_at,
                    "score": metrics.get("sleep_score"),
                    "avg_hr": metrics.get("avg_sleep_heart_rate_bpm"),
                    "avg_spo2": metrics.get("avg_sleep_spo2_percent"),
                    "avg_hrv_ms": metrics.get("avg_sleep_hrv_ms"),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "raw": {
                        **_normalized_metadata(record),
                        "sleep_source": source_kind,
                        "sleep_day": day,
                    },
                },
            )
            if not rows or rows[0].get("id") is None:
                conn.commit()
                return True

            session_id = int(rows[0]["id"])
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM public.sleep_stages WHERE sleep_session_id = %s",
                    (session_id,),
                )
                if source_kind == "watch" and parsed.stages:
                    for stage in parsed.stages:
                        cur.execute(
                            "INSERT INTO public.sleep_stages "
                            "(sleep_session_id, stage, start_at, end_at, raw) "
                            "VALUES (%s, %s, %s, %s, %s)",
                            (
                                session_id,
                                stage["stage"],
                                stage["start_at"],
                                stage["end_at"],
                                Jsonb({
                                    "state_code": stage["state"],
                                    "duration_min": stage["duration_min"],
                                }),
                            ),
                        )
            conn.commit()
        return True

    def upsert_normalized_records(self, records: list[dict[str, Any]]) -> int:
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        handled = 0

        for record in records:
            if not isinstance(record, dict):
                continue
            if record.get("key") == "sleep":
                handled += int(self._upsert_sleep(record))
                continue
            write = self._write_for_record(record)
            if write is None:
                continue
            table, on_conflict, body = write
            grouped.setdefault((table, on_conflict), []).append(body)

        if grouped:
            with self._connect() as conn:
                for (table, on_conflict), bodies in grouped.items():
                    deduped = _deduplicate_upsert_bodies(on_conflict, bodies)
                    self._upsert_table_with_conn(
                        conn,
                        table=table,
                        on_conflict=on_conflict,
                        body=deduped,
                    )
                    handled += len(deduped)
                conn.commit()
        return handled

    def upsert_normalized_record(self, record: dict[str, Any]) -> bool:
        if not isinstance(record, dict):
            return False
        if record.get("key") == "sleep":
            return self._upsert_sleep(record)
        write = self._write_for_record(record)
        if write is None:
            return False
        table, on_conflict, body = write
        self._upsert_table(table=table, on_conflict=on_conflict, body=body)
        return True

    def delete_raw_type(self, *, record_type: str, source: str = "xiaomi") -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM public.raw_records WHERE source = %s AND record_type = %s",
                    (source, record_type),
                )
            conn.commit()

    def save_raw(
        self,
        *,
        record_type: str,
        payload: Any,
        measured_at: str | None = None,
        source_record_id: str | None = None,
        source: str = "xiaomi",
    ) -> str:
        rid = source_record_id or stable_source_record_id(record_type, payload)
        self._upsert_table(
            table="raw_records",
            on_conflict="source,record_type,source_record_id",
            body={
                "source": source,
                "record_type": record_type,
                "source_record_id": rid,
                "measured_at": measured_at,
                "payload": payload,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        return rid

    def load_raw_payloads(
        self,
        record_type: str,
        *,
        source: str = "xiaomi",
        descending: bool = False,
        limit: int | None = None,
    ) -> list[Any]:
        direction = "DESC" if descending else "ASC"
        query = (
            f"SELECT payload FROM public.raw_records "
            f"WHERE source = %s AND record_type = %s "
            f"ORDER BY fetched_at {direction}"
        )
        params: list[Any] = [source, record_type]
        if limit is not None:
            query += " LIMIT %s"
            params.append(int(limit))
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
                rows = cur.fetchall()
        return [row.get("payload") for row in rows if isinstance(row, dict)]

    def load_latest_glucose_timestamp_ms(self, source: str = "nightscout") -> int | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT measured_at FROM public.glucose_samples "
                    "WHERE source = %s ORDER BY measured_at DESC LIMIT 1",
                    (source,),
                )
                row = cur.fetchone()
        if not row or not row.get("measured_at"):
            return None
        measured_at = row["measured_at"]
        if isinstance(measured_at, datetime):
            if measured_at.tzinfo is None:
                measured_at = measured_at.replace(tzinfo=timezone.utc)
            return int(measured_at.timestamp() * 1000)
        try:
            parsed = datetime.fromisoformat(str(measured_at).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp() * 1000)
        except ValueError:
            return None

    def load_latest_nightscout_glucose_rows(self, count: int) -> list[dict[str, Any]]:
        if int(count) <= 0:
            raise ValueError("count must be positive")
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT measured_at, glucose_mmol_l FROM public.glucose_samples "
                    "WHERE source = 'nightscout' ORDER BY measured_at DESC LIMIT %s",
                    (int(count),),
                )
                rows = cur.fetchall()
        return [serialize_pg_row(dict(row)) for row in rows]

    def load_current_wearable_sid(self) -> str:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT sid FROM public.health_records "
                    "WHERE source = 'xiaomi' AND key = 'resting_heart_rate' "
                    "AND sid IS NOT NULL ORDER BY measured_at DESC LIMIT 1"
                )
                row = cur.fetchone()
        if not row:
            raise ValueError("No current Xiaomi wearable SID is available")
        sid = str(row.get("sid") or "").strip()
        if not sid:
            raise ValueError("Current Xiaomi wearable SID is empty")
        return sid

    def load_glucose_mirror_checkpoint_ms(self) -> int | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT next_start_time FROM public.xiaomi_sync_state "
                    "WHERE source = 'nightscout_to_xiaomi' "
                    "AND key = 'single_blood_sugar' LIMIT 1"
                )
                row = cur.fetchone()
        if not row or row.get("next_start_time") is None:
            return None
        try:
            return int(row["next_start_time"])
        except (TypeError, ValueError):
            return None

    def load_nightscout_glucose_samples_after(
        self,
        since_ms: int,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if int(limit) <= 0:
            raise ValueError("limit must be positive")
        since_dt = datetime.fromtimestamp(int(since_ms) / 1000.0, tz=timezone.utc)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT source_record_id, measured_at, glucose_mmol_l "
                    "FROM public.glucose_samples "
                    "WHERE source = 'nightscout' AND measured_at > %s "
                    "ORDER BY measured_at ASC LIMIT %s",
                    (since_dt, int(limit)),
                )
                rows = cur.fetchall()
        return [serialize_pg_row(dict(row)) for row in rows]

    def remember_glucose_mirror_checkpoint_ms(self, checkpoint_ms: int) -> int:
        checkpoint = int(checkpoint_ms)
        if checkpoint <= 0:
            raise ValueError("checkpoint_ms must be positive")
        self._update_sync_state(
            "single_blood_sugar",
            source="nightscout_to_xiaomi",
            next_start_time=checkpoint,
        )
        return checkpoint

    def load_cgm_mirror_state(self) -> dict[str, Any]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT next_start_time, source_check_detail "
                    "FROM public.xiaomi_sync_state "
                    "WHERE source = %s AND key = %s LIMIT 1",
                    (_CGM_STATE_SOURCE, _CGM_STATE_KEY),
                )
                row = cur.fetchone()
        return serialize_pg_row(dict(row)) if row else {}

    def save_cgm_mirror_state(
        self,
        *,
        checkpoint_ms: int,
        detail: dict[str, Any],
    ) -> None:
        self._update_sync_state(
            _CGM_STATE_KEY,
            source=_CGM_STATE_SOURCE,
            next_start_time=int(checkpoint_ms),
            source_check_detail=detail,
            source_checked_at=datetime.now(timezone.utc).isoformat(),
            source_check_status="success",
        )

    def upsert_glucose_samples(self, samples: list[dict[str, Any]]) -> int:
        if not samples:
            return 0
        self._upsert_table(
            table="glucose_samples",
            body=samples,
            on_conflict="source,source_record_id",
        )
        return len(samples)

    def save_sync_job(self, job: dict[str, object]) -> None:
        self._upsert_table(
            table="xiaomi_sync_jobs",
            on_conflict="job_id",
            body={
                "job_id": str(job["job_id"]),
                "metric": job.get("metric"),
                "status": str(job.get("status") or "queued"),
                "created_at": job.get("created_at"),
                "started_at": job.get("started_at"),
                "completed_at": job.get("completed_at"),
                "result": job.get("result"),
                "error": job.get("error"),
            },
        )

    def load_sync_job(self, job_id: str) -> dict[str, object] | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT job_id, metric, status, created_at, started_at, "
                    "completed_at, result, error "
                    "FROM public.xiaomi_sync_jobs WHERE job_id = %s LIMIT 1",
                    (job_id,),
                )
                row = cur.fetchone()
        return serialize_pg_row(dict(row)) if row else None

    def load_latest_sync_job(self, metric: str) -> dict[str, object] | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT job_id, metric, status, created_at, started_at, "
                    "completed_at, result, error "
                    "FROM public.xiaomi_sync_jobs "
                    "WHERE metric = %s AND status IN ('completed', 'failed') "
                    "ORDER BY completed_at DESC NULLS LAST LIMIT 1",
                    (metric,),
                )
                row = cur.fetchone()
        return serialize_pg_row(dict(row)) if row else None

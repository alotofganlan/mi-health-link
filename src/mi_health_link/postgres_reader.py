from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .mcp_health_data import METRIC_SOURCES, MetricSource
from .postgres_schema import (
    connect_postgres,
    import_psycopg,
    serialize_pg_row,
    serialize_pg_value,
)


@dataclass
class PostgresHealthReader:
    """Self-hosted PostgreSQL reader matching NormalizedHealthReader's contract."""

    dsn: str

    def _connect(self):
        return connect_postgres(self.dsn)

    @staticmethod
    def _source(metric: str) -> MetricSource:
        source = METRIC_SOURCES.get(metric)
        if source is None:
            raise ValueError(f"Unsupported metric: {metric}")
        return source

    def query(
        self,
        metric: str,
        *,
        start_at: str,
        end_at: str,
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        source = self._source(metric)
        if limit < 1 or limit > 5000:
            raise ValueError("limit must be between 1 and 5000")
        if offset < 0:
            raise ValueError("offset must not be negative")

        _, sql, _, _ = import_psycopg()
        where_parts = [
            sql.SQL("source = %s"),
            sql.SQL("{} >= %s::timestamptz").format(sql.Identifier(source.time_column)),
            sql.SQL("{} <= %s::timestamptz").format(sql.Identifier(source.time_column)),
        ]
        params: list[Any] = [source.source, start_at, end_at]
        if source.key_filter:
            where_parts.append(sql.SQL("key = %s"))
            params.append(metric)

        stmt = sql.SQL(
            "SELECT * FROM public.{table} WHERE {where} "
            "ORDER BY {time_col} ASC, id ASC LIMIT %s OFFSET %s"
        ).format(
            table=sql.Identifier(source.table),
            where=sql.SQL(" AND ").join(where_parts),
            time_col=sql.Identifier(source.time_column),
        )
        params.extend([int(limit), int(offset)])

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(stmt, params)
                rows = [serialize_pg_row(dict(row)) for row in cur.fetchall()]

                if metric == "diet" and rows:
                    meal_ids = [
                        int(row["id"])
                        for row in rows
                        if row.get("id") is not None
                    ]
                    items_by_meal: dict[int, list[dict[str, Any]]] = {
                        meal_id: [] for meal_id in meal_ids
                    }
                    if meal_ids:
                        cur.execute(
                            "SELECT * FROM public.diet_food_items "
                            "WHERE diet_meal_id = ANY(%s) "
                            "ORDER BY diet_meal_id ASC, item_index ASC, id ASC",
                            (meal_ids,),
                        )
                        for item in cur.fetchall():
                            serialized = serialize_pg_row(dict(item))
                            parent_id = serialized.get("diet_meal_id")
                            if isinstance(parent_id, int) and parent_id in items_by_meal:
                                items_by_meal[parent_id].append(serialized)
                    for row in rows:
                        meal_id = row.get("id")
                        row["diet_food_items"] = (
                            items_by_meal.get(int(meal_id), [])
                            if meal_id is not None
                            else []
                        )

        return {
            "metric": metric,
            "count": len(rows),
            "records": rows,
        }

    def query_all(
        self,
        metric: str,
        *,
        start_at: str,
        end_at: str,
        page_size: int = 1000,
        max_records: int = 20000,
    ) -> dict[str, Any]:
        """Read a complete time window using internal pagination."""
        if page_size < 1 or page_size > 5000:
            raise ValueError("page_size must be between 1 and 5000")
        if max_records < page_size:
            raise ValueError("max_records must be at least page_size")

        records: list[dict[str, Any]] = []
        offset = 0
        while offset < max_records:
            page = self.query(
                metric,
                start_at=start_at,
                end_at=end_at,
                limit=min(page_size, max_records - offset),
                offset=offset,
            )
            rows = page.get("records") if isinstance(page, dict) else []
            if not isinstance(rows, list):
                rows = []
            clean_rows = [row for row in rows if isinstance(row, dict)]
            records.extend(clean_rows)
            if len(clean_rows) < page_size:
                break
            offset += len(clean_rows)

        truncated = len(records) >= max_records
        return {
            "metric": metric,
            "count": len(records),
            "records": records,
            "truncated": truncated,
        }

    def query_daily_summaries(
        self,
        metric: str,
        *,
        start_at: str,
        end_at: str,
        timezone: str,
    ) -> dict[str, Any]:
        if metric != "heart_rate":
            raise ValueError(f"Daily summaries are not supported for: {metric}")
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT day, sample_count, avg_bpm, min_bpm, max_bpm "
                    "FROM public.get_morning_heart_rate_daily("
                    "%s::timestamptz, %s::timestamptz, %s::text)",
                    (start_at, end_at, timezone),
                )
                rows = [serialize_pg_row(dict(row)) for row in cur.fetchall()]

        days: list[dict[str, Any]] = []
        for row in rows:
            day = row.get("day")
            if not isinstance(day, str):
                continue
            summary: dict[str, Any] = {
                "count": int(row.get("sample_count") or 0),
                "field": "bpm",
            }
            for source_col, target_col in (
                ("avg_bpm", "avg"),
                ("min_bpm", "min"),
                ("max_bpm", "max"),
            ):
                value = row.get(source_col)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    summary[target_col] = float(value)
            days.append({"day": day, "summary": summary})
        return {"metric": metric, "days": days}

    def coverage(
        self,
        metric: str,
        *,
        start_at: str,
        end_at: str,
    ) -> dict[str, Any]:
        source = self._source(metric)
        _, sql, _, _ = import_psycopg()
        where_parts = [
            sql.SQL("source = %s"),
            sql.SQL("{} >= %s::timestamptz").format(sql.Identifier(source.time_column)),
            sql.SQL("{} <= %s::timestamptz").format(sql.Identifier(source.time_column)),
        ]
        params: list[Any] = [source.source, start_at, end_at]
        if source.key_filter:
            where_parts.append(sql.SQL("key = %s"))
            params.append(metric)

        stmt = sql.SQL(
            "SELECT COUNT(*) AS count, "
            "MIN({time_col}) AS first_at, "
            "MAX({time_col}) AS latest_at "
            "FROM public.{table} WHERE {where}"
        ).format(
            time_col=sql.Identifier(source.time_column),
            table=sql.Identifier(source.table),
            where=sql.SQL(" AND ").join(where_parts),
        )

        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(stmt, params)
                row = cur.fetchone() or {}

        return {
            "metric": metric,
            "count": int(row.get("count") or 0),
            "first_at": serialize_pg_value(row.get("first_at")),
            "latest_at": serialize_pg_value(row.get("latest_at")),
        }

    def range_checks(
        self,
        metric: str,
        *,
        start_at: str,
        end_at: str,
    ) -> list[dict[str, Any]]:
        source = self._source(metric)
        if source.source != "xiaomi":
            return []
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT range_start, range_end, checked_at, status "
                    "FROM public.xiaomi_coverage_ranges "
                    "WHERE source = 'xiaomi' AND key = %s "
                    "AND range_end >= %s::timestamptz "
                    "AND range_start <= %s::timestamptz "
                    "ORDER BY range_start ASC",
                    (metric, start_at, end_at),
                )
                rows = cur.fetchall()
        return [serialize_pg_row(dict(row)) for row in rows]

    def source_check(self, metric: str) -> dict[str, Any] | None:
        source = self._source(metric)
        if source.source != "xiaomi":
            return None
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT source_checked_at, source_check_status, source_latest_at, "
                    "next_recheck_at, empty_check_count "
                    "FROM public.xiaomi_sync_state "
                    "WHERE source = 'xiaomi' AND key = %s LIMIT 1",
                    (metric,),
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

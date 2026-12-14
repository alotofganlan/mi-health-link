from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx


DEFAULT_MIGRATION_TABLES: tuple[str, ...] = (
    "health_records",
    "heart_rate_samples",
)


class SQLiteMigrationError(RuntimeError):
    """Raised when migrating Supabase records into SQLite fails."""

    def __init__(
        self,
        message: str,
        *,
        stage: str | None = None,
        table: str | None = None,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.table = table
        self.field = field


@dataclass(frozen=True)
class MigrationResult:
    sqlite_path: Path
    table_counts: dict[str, int]
    pages_fetched: dict[str, int]


def migrate_supabase_to_sqlite(
    *,
    supabase_url: str,
    service_role_key: str,
    sqlite_path: Path | str,
    tables: Sequence[str] = DEFAULT_MIGRATION_TABLES,
    page_size: int = 1000,
    transport: httpx.BaseTransport | None = None,
) -> MigrationResult:
    raise NotImplementedError("SQLite migration is not implemented yet")


class SQLiteHealthReader:
    """Read normalized health records from a local SQLite database."""

    def __init__(self, sqlite_path: Path | str) -> None:
        self.sqlite_path = Path(sqlite_path)

    def query(
        self,
        metric: str,
        *,
        start_at: str,
        end_at: str,
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        raise NotImplementedError("SQLiteHealthReader.query is not implemented yet")

    def close(self) -> None:
        return None

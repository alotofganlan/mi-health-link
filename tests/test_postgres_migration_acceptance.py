from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import dotenv
import httpx
import jwt
import mcp.server.auth.handlers.token as mcp_token_handler
import mcp.server.auth.middleware.bearer_auth as mcp_bearer_auth
import psycopg
import pytest

import mi_health_link.config as mhl_config
import mi_health_link.mcp_config as mhl_mcp_config
from mi_health_link.mcp_config import load_mcp_settings
from mi_health_link.mcp_health_data import NormalizedHealthReader
from mi_health_link.mcp_server import create_mcp_app, create_stdio_mcp_server
from mi_health_link.migrate_postgres import (
    migrate_supabase_to_postgres,
    verify_migration,
)
from mi_health_link.postgres_reader import PostgresHealthReader
from mi_health_link.postgres_schema import (
    ALL_TABLES,
    connect_postgres,
    init_postgres_schema,
    serialize_pg_row,
)
from mi_health_link.self_hosted_oauth import (
    SelfHostedOAuthConfigError,
    SelfHostedOAuthProvider,
    create_self_hosted_oauth_mcp_app,
    load_self_hosted_oauth_settings,
)
from mi_health_link.storage import resolve_storage_backend


# ---------------------------------------------------------------------------
# Constants & canonical mock fixtures
# ---------------------------------------------------------------------------

# Fixed deterministic clock deliberately 11+ months before wall clock so any
# verifier accidentally falling back to PyJWT's system clock fails immediately.
FIXED_CLOCK_START = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
QUERY_WINDOW_START = "2026-01-01T00:00:00Z"
QUERY_WINDOW_END = "2026-01-01T01:00:00Z"
NEXT_DAY_WINDOW_START = "2026-01-02T00:00:00Z"
NEXT_DAY_WINDOW_END = "2026-01-02T01:00:00Z"

MOCK_SUPABASE_ORIGIN = "https://mock-supabase.invalid"
MOCK_LEGACY_ISSUER = f"{MOCK_SUPABASE_ORIGIN}/auth/v1"
MOCK_LEGACY_JWKS_URL = f"{MOCK_LEGACY_ISSUER}/.well-known/jwks.json"
MOCK_LEGACY_PUBLISHABLE_KEY = "sb_publishable_mock_acceptance_only"
MOCK_LEGACY_SERVICE_ROLE_KEY = "sb_secret_mock_acceptance_do_not_leak"
MOCK_LEGACY_KID = "legacy-mock-key-1"

SELF_HOSTED_ORIGIN = "https://health.example.test"
SELF_HOSTED_PUBLIC_URL = f"{SELF_HOSTED_ORIGIN}/mcp"
SELF_HOSTED_ISSUER_URL = SELF_HOSTED_ORIGIN
SELF_HOSTED_CLIENT_ID = "mi-health-link-acceptance-client"
SELF_HOSTED_REDIRECT_URI = "https://client.example.test/callback"
SELF_HOSTED_KID = "self-hosted-key-1"

ACCEPTED_TABLES: tuple[str, ...] = ("health_records", "heart_rate_samples")
HEALTH_RECORDS_BUSINESS_FIELDS: tuple[str, ...] = (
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
)
HEART_RATE_BUSINESS_FIELDS: tuple[str, ...] = (
    "source",
    "measured_at",
    "bpm",
    "source_record_id",
    "raw",
)
TIMESTAMP_FIELDS: frozenset[str] = frozenset({"measured_at", "source_updated_at"})
JSON_FIELDS: frozenset[str] = frozenset({"value", "metrics", "raw"})
EXCLUDED_AUDIT_FIELDS: frozenset[str] = frozenset(
    {"id", "created_at", "updated_at", "imported_at"}
)

ENV_PREFIXES_TO_CLEAR: tuple[str, ...] = (
    "SUPABASE_",
    "MCP_",
    "DATABASE_",
    "MIGRATION_DATABASE_",
    "POSTGRES_",
    "STORAGE_",
    "SQLITE_",
    "XIAOMI_",
    "WAKE_",
    "ALGO_CURSE_",
    "NIGHTSCOUT_",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


def make_record_a() -> dict[str, Any]:
    return {
        "id": 101,
        "source": "xiaomi",
        "key": "temperature_characteristic",
        "source_record_id": "a",
        "measured_at": "2026-01-01T00:00:00Z",
        "source_updated_at": None,
        "sid": None,
        "zone_name": "Asia/Shanghai",
        "zone_offset": 28800,
        "value": {"v": 0},
        "metrics": {},
        "created_at": "2026-01-01T00:00:05Z",
        "updated_at": "2026-01-01T00:00:05Z",
    }


def make_record_b() -> dict[str, Any]:
    return {
        "id": 102,
        "source": "xiaomi",
        "key": "temperature_characteristic",
        "source_record_id": "b",
        "measured_at": "2026-01-01T01:00:00Z",
        "source_updated_at": "2026-01-01T01:01:00Z",
        "sid": "007",
        "zone_name": "Asia/Shanghai",
        "zone_offset": 28800,
        "value": {"v": 36.5},
        "metrics": {"tags": ["晨间", "复测"]},
        "created_at": "2026-01-01T01:01:05Z",
        "updated_at": "2026-01-01T01:01:05Z",
    }


def make_record_h() -> dict[str, Any]:
    return {
        "id": 201,
        "source": "xiaomi",
        "measured_at": "2026-01-01T00:30:00Z",
        "bpm": 72,
        "source_record_id": "h",
        "raw": {
            "key": "heart_rate",
            "sid": None,
            "zone_name": "Asia/Shanghai",
            "zone_offset": 28800,
        },
        "created_at": "2026-01-01T00:30:05Z",
    }


def make_standard_snapshot() -> dict[str, list[dict[str, Any]]]:
    return {
        "health_records": [make_record_a(), make_record_b()],
        "heart_rate_samples": [make_record_h()],
    }


# ---------------------------------------------------------------------------
# Deterministic injectable clock (NEVER patches jwt.api_jwt.datetime)
# ---------------------------------------------------------------------------


class FrozenClock:
    def __init__(self, initial: datetime) -> None:
        self._current = initial.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._current

    def timestamp(self) -> float:
        return self._current.timestamp()

    def advance(self, *, seconds: float) -> None:
        self._current = self._current + timedelta(seconds=seconds)


class _SDKTimeProxy:
    """Only feeds the injected clock to third-party mcp SDK time.time() checks.

    PyJWT's datetime is intentionally NEVER monkeypatched so SelfHostedOAuthProvider
    must enforce expiry/nbf/iat against its own unified clock callable.
    """

    def __init__(self, clock: FrozenClock) -> None:
        self._clock = clock

    def time(self) -> float:
        return self._clock.timestamp()

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


# ---------------------------------------------------------------------------
# Comparison helpers (strict instant, strict JSON type/order, privacy-safe)
# ---------------------------------------------------------------------------


class OutboundNetworkBlockedError(RuntimeError):
    """Raised when test code attempts any unmocked or closed outbound connection."""


class SnapshotMismatchError(AssertionError):
    """Raised when reopened PostgreSQL does not match the source snapshot."""


def _parse_iso_instant(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        parsed = value.strip().replace("Z", "+00:00")
        if len(parsed) >= 3 and parsed[-3] in "+-" and parsed[-2:].isdigit():
            parsed = parsed + ":00"
        dt = datetime.fromisoformat(parsed)
    else:
        raise TypeError(f"Expected ISO timestamp or datetime, got {type(value).__name__}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _strict_json_equal(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_strict_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(_strict_json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _table_business_key(table: str, row: dict[str, Any]) -> tuple[Any, ...]:
    if table == "health_records":
        return (row.get("source"), row.get("key"), row.get("source_record_id"))
    if table == "heart_rate_samples":
        instant = _parse_iso_instant(row.get("measured_at"))
        return (row.get("source"), instant.isoformat() if instant else None)
    raise ValueError(f"Unsupported table for comparison: {table}")


def _table_business_fields(table: str) -> tuple[str, ...]:
    if table == "health_records":
        return HEALTH_RECORDS_BUSINESS_FIELDS
    if table == "heart_rate_samples":
        return HEART_RATE_BUSINESS_FIELDS
    raise ValueError(f"Unsupported table for comparison: {table}")


def assert_postgres_matches_snapshot(
    pg_dsn: str,
    snapshot: dict[str, list[dict[str, Any]]],
) -> None:
    """Compare source snapshot against a freshly reopened PostgreSQL connection.

    Reports table name, business key, and field name on mismatch while strictly
    omitting sensitive health values from error messages.
    """
    with connect_postgres(pg_dsn) as conn:
        for table, expected_rows in snapshot.items():
            with conn.cursor() as cur:
                cur.execute(f'SELECT * FROM public."{table}"')
                actual_rows = [serialize_pg_row(dict(r)) for r in cur.fetchall()]

            expected_by_key = {
                _table_business_key(table, row): row for row in expected_rows
            }
            actual_by_key = {
                _table_business_key(table, row): row for row in actual_rows
            }

            missing_keys = sorted(
                set(expected_by_key) - set(actual_by_key), key=repr
            )
            extra_keys = sorted(
                set(actual_by_key) - set(expected_by_key), key=repr
            )

            issues: list[str] = []
            if missing_keys:
                issues.append(f"table={table} missing_keys={missing_keys!r}")
            if extra_keys:
                issues.append(f"table={table} extra_keys={extra_keys!r}")
            if len(actual_rows) != len(expected_rows) and not issues:
                issues.append(
                    f"table={table} count_mismatch expected={len(expected_rows)} actual={len(actual_rows)}"
                )

            fields = _table_business_fields(table)
            for key in sorted(set(expected_by_key) & set(actual_by_key), key=repr):
                exp_row = expected_by_key[key]
                act_row = actual_by_key[key]
                differing_fields: list[str] = []
                for col in fields:
                    if col in EXCLUDED_AUDIT_FIELDS:
                        continue
                    exp_val = exp_row.get(col)
                    act_val = act_row.get(col)
                    if col in TIMESTAMP_FIELDS:
                        equal = _parse_iso_instant(exp_val) == _parse_iso_instant(act_val)
                    elif col in JSON_FIELDS:
                        equal = _strict_json_equal(exp_val, act_val)
                    else:
                        equal = type(exp_val) is type(act_val) and exp_val == act_val
                    if not equal:
                        differing_fields.append(col)
                if differing_fields:
                    # Deliberately omit expected/actual field values to avoid leaking health data.
                    issues.append(
                        f"table={table} key={key!r} mismatched_fields={differing_fields!r}"
                    )

            if issues:
                raise SnapshotMismatchError("; ".join(issues))


def _normalize_query_record(metric: str, row: dict[str, Any]) -> dict[str, Any]:
    table = "heart_rate_samples" if metric == "heart_rate" else "health_records"
    normalized: dict[str, Any] = {}
    for col in _table_business_fields(table):
        val = row.get(col)
        if col in TIMESTAMP_FIELDS:
            instant = _parse_iso_instant(val)
            normalized[col] = instant.isoformat() if instant else None
        else:
            normalized[col] = val
    return normalized


def assert_query_results_match(
    metric: str,
    target_result: dict[str, Any],
    legacy_result: dict[str, Any],
) -> None:
    assert target_result["metric"] == legacy_result["metric"] == metric
    assert target_result["count"] == legacy_result["count"]
    target_records = [
        _normalize_query_record(metric, r) for r in target_result["records"]
    ]
    legacy_records = [
        _normalize_query_record(metric, r) for r in legacy_result["records"]
    ]
    assert len(target_records) == len(legacy_records)
    for idx, (dst, leg) in enumerate(zip(target_records, legacy_records)):
        assert _strict_json_equal(dst, leg), (
            f"Query record mismatch at index {idx} for metric={metric}"
        )


# ---------------------------------------------------------------------------
# Ephemeral PostgreSQL 16 (Unix socket only; full try/finally cleanup guard)
# ---------------------------------------------------------------------------


def _find_pg_bin(name: str) -> str | None:
    direct = shutil.which(name)
    if direct:
        return direct
    for candidate in sorted(
        Path("/usr/lib/postgresql").glob(f"*/bin/{name}"), reverse=True
    ):
        if candidate.is_file():
            return str(candidate)
    return None


@pytest.fixture(scope="module")
def ephemeral_pg_cluster(tmp_path_factory: pytest.TempPathFactory):
    initdb = _find_pg_bin("initdb")
    pg_ctl = _find_pg_bin("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.fail(
            "Local PostgreSQL binaries (initdb/pg_ctl) are required for acceptance tests"
        )

    base = tmp_path_factory.mktemp("pg")
    data_dir = base / "d"
    sock_dir = base / "s"
    log_file = base / "pg.log"
    started = False
    try:
        sock_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                initdb,
                "-D",
                str(data_dir),
                "-U",
                "postgres",
                "--auth=trust",
                "--encoding=UTF8",
                "--no-locale",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            [
                pg_ctl,
                "-D",
                str(data_dir),
                "-l",
                str(log_file),
                "-o",
                f"-c listen_addresses='' -k {sock_dir}",
                "-w",
                "start",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        started = True
        dsn = f"postgresql://postgres@/postgres?host={quote(str(sock_dir), safe='')}"
        init_postgres_schema(dsn)
        yield {"dsn": dsn, "base": base, "data_dir": data_dir, "sock_dir": sock_dir}
    finally:
        if started or (data_dir / "postmaster.pid").exists():
            subprocess.run(
                [pg_ctl, "-D", str(data_dir), "-m", "fast", "-w", "stop"],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            assert not (data_dir / "postmaster.pid").exists(), (
                "PostgreSQL postmaster did not exit cleanly"
            )
        if base.exists():
            shutil.rmtree(base, ignore_errors=False)


# ---------------------------------------------------------------------------
# Ephemeral RSA keys, JWT signing helpers, and Mock Supabase (read-only)
# ---------------------------------------------------------------------------


def _generate_rsa_key_pair() -> tuple[rsa.RSAPrivateKey, str]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    return private_key, pem


def _rsa_jwk(
    private_key: rsa.RSAPrivateKey,
    *,
    kid: str,
    use: str = "sig",
    alg: str = "RS256",
) -> dict[str, Any]:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk["kid"] = kid
    jwk["use"] = use
    jwk["alg"] = alg
    return jwk


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _sign_jwt(
    private_key: rsa.RSAPrivateKey,
    *,
    kid: str,
    issuer: str,
    audience: str,
    subject: str,
    scope: str,
    now_ts: float,
    ttl_seconds: int = 3600,
    client_id: str = SELF_HOSTED_CLIENT_ID,
) -> str:
    iat = int(now_ts)
    exp = iat + ttl_seconds
    return jwt.encode(
        {
            "sub": subject,
            "iss": issuer,
            "aud": audience,
            "iat": iat,
            "nbf": min(iat, exp),
            "exp": exp,
            "scope": scope,
            "client_id": client_id,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": kid},
    )


@dataclass
class MockSupabaseServer:
    tables: dict[str, list[dict[str, Any]]]
    legacy_private_key: rsa.RSAPrivateKey
    rest_open: bool = True
    jwks_open: bool = True
    fail_on_page: dict[tuple[str, int], int] = field(default_factory=dict)
    custom_page_responses: dict[tuple[str, int], httpx.Response] = field(
        default_factory=dict
    )
    omit_content_range_total: bool = False
    rest_read_requests: list[httpx.Request] = field(default_factory=list)
    write_requests: list[httpx.Request] = field(default_factory=list)
    jwks_requests: list[httpx.Request] = field(default_factory=list)
    table_page_requests: dict[str, int] = field(default_factory=dict)

    def close(self) -> None:
        self.rest_open = False
        self.jwks_open = False

    def open_legacy(self, tables: dict[str, list[dict[str, Any]]] | None = None) -> None:
        if tables is not None:
            self.tables = tables
        self.rest_open = True
        self.jwks_open = True

    def reset_counters(self) -> None:
        self.rest_read_requests.clear()
        self.write_requests.clear()
        self.jwks_requests.clear()
        self.table_page_requests.clear()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/auth/v1/.well-known/jwks.json":
            if not self.jwks_open:
                raise OutboundNetworkBlockedError(
                    f"Blocked request to closed mock legacy JWKS endpoint: {request.url}"
                )
            self.jwks_requests.append(request)
            return httpx.Response(
                200,
                json={"keys": [_rsa_jwk(self.legacy_private_key, kid=MOCK_LEGACY_KID)]},
                request=request,
            )

        if path.startswith("/rest/v1/"):
            if not self.rest_open:
                raise OutboundNetworkBlockedError(
                    f"Blocked request to closed mock Supabase REST endpoint: {request.url}"
                )
            if request.method.upper() != "GET":
                self.write_requests.append(request)
                return httpx.Response(
                    405,
                    json={"message": "Read-only mock source rejects write requests"},
                    request=request,
                )

            table = path.removeprefix("/rest/v1/")
            if table not in self.tables:
                return httpx.Response(
                    404,
                    json={"message": f"Unknown table: {table}"},
                    request=request,
                )

            self.rest_read_requests.append(request)
            params = request.url.params

            limit: int | None = None
            offset = 0
            if "limit" in params:
                limit = int(params["limit"])
            if "offset" in params:
                offset = int(params["offset"])
            range_header = request.headers.get("range")
            if range_header and "-" in range_header and limit is None:
                start_s, end_s = range_header.split("-", 1)
                offset = int(start_s)
                limit = int(end_s) - offset + 1

            page_index = (offset // limit) if (limit and limit > 0) else 0
            if range_header is not None or params.get("select") == "*":
                self.table_page_requests[table] = self.table_page_requests.get(table, 0) + 1
                custom = self.custom_page_responses.get((table, page_index))
                if custom is not None:
                    return httpx.Response(
                        custom.status_code,
                        content=custom.content,
                        headers=dict(custom.headers),
                        request=request,
                    )
                fault_status = self.fail_on_page.get((table, page_index))
                if fault_status is not None:
                    return httpx.Response(
                        fault_status,
                        json={"message": f"Simulated upstream HTTP {fault_status}"},
                        request=request,
                    )

            rows = [dict(row) for row in self.tables[table]]

            source_filter = params.get("source")
            if source_filter and source_filter.startswith("eq."):
                expected_source = source_filter[3:]
                rows = [r for r in rows if r.get("source") == expected_source]

            key_filter = params.get("key")
            if key_filter and key_filter.startswith("eq."):
                expected_key = key_filter[3:]
                rows = [r for r in rows if r.get("key") == expected_key]

            for expr in params.get_list("measured_at"):
                if expr == "not.is.null":
                    rows = [r for r in rows if r.get("measured_at") is not None]
                elif expr.startswith("gte."):
                    bound = _parse_iso_instant(expr[4:])
                    rows = [
                        r
                        for r in rows
                        if (inst := _parse_iso_instant(r.get("measured_at"))) is not None
                        and bound is not None
                        and inst >= bound
                    ]
                elif expr.startswith("lte."):
                    bound = _parse_iso_instant(expr[4:])
                    rows = [
                        r
                        for r in rows
                        if (inst := _parse_iso_instant(r.get("measured_at"))) is not None
                        and bound is not None
                        and inst <= bound
                    ]

            order_param = params.get("order") or ""
            if order_param:
                first_clause = order_param.split(",")[0]
                col_name, _, direction = first_clause.partition(".")
                reverse = direction.lower() == "desc"

                def _sort_key(row: dict[str, Any]) -> Any:
                    val = row.get(col_name)
                    if col_name in TIMESTAMP_FIELDS and val is not None:
                        return _parse_iso_instant(val)
                    return "" if val is None else val

                rows.sort(key=_sort_key, reverse=reverse)

            total = len(rows)
            if total == 0:
                headers = {} if self.omit_content_range_total else {"Content-Range": "*/0"}
                return httpx.Response(200, json=[], headers=headers, request=request)
            if offset >= total:
                headers = {} if self.omit_content_range_total else {"Content-Range": f"*/{total}"}
                return httpx.Response(
                    416,
                    json={"message": "Requested range not satisfiable"},
                    headers=headers,
                    request=request,
                )
            sliced = rows[offset : offset + limit] if limit is not None else rows[offset:]
            end_idx = offset + len(sliced) - 1
            headers = (
                {}
                if self.omit_content_range_total
                else {"Content-Range": f"{offset}-{end_idx}/{total}"}
            )
            return httpx.Response(200, json=sliced, headers=headers, request=request)

        raise OutboundNetworkBlockedError(
            f"Blocked unmatched Supabase path: {request.method} {request.url}"
        )


# ---------------------------------------------------------------------------
# Isolation harness (env, cwd, dotenv, full sync/async/socket network block)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ephemeral_rsa_keys() -> tuple[rsa.RSAPrivateKey, str, rsa.RSAPrivateKey]:
    self_hosted_key, self_hosted_pem = _generate_rsa_key_pair()
    legacy_key, _ = _generate_rsa_key_pair()
    return self_hosted_key, self_hosted_pem, legacy_key


@dataclass
class AcceptanceHarness:
    tmp_path: Path
    work_dir: Path
    pg_dsn: str
    clock: FrozenClock
    mock_supabase: MockSupabaseServer
    self_hosted_private_key: rsa.RSAPrivateKey
    self_hosted_private_key_pem: str
    legacy_private_key: rsa.RSAPrivateKey
    monkeypatch: pytest.MonkeyPatch

    def clear_all_app_env(self) -> None:
        for key in list(os.environ):
            if any(key.startswith(prefix) for prefix in ENV_PREFIXES_TO_CLEAR):
                self.monkeypatch.delenv(key, raising=False)

    def configure_self_hosted_pg_oauth_env(
        self,
        *,
        include_signing_key: bool = True,
        allowed_subject: str | None = "alice",
        required_scopes: str = "openid",
        include_database_url: bool = True,
    ) -> None:
        self.clear_all_app_env()
        self.monkeypatch.setenv("STORAGE_BACKEND", "postgres")
        if include_database_url:
            self.monkeypatch.setenv("DATABASE_URL", self.pg_dsn)
        self.monkeypatch.setenv("MCP_PUBLIC_URL", SELF_HOSTED_PUBLIC_URL)
        self.monkeypatch.setenv(
            "MCP_SELF_HOSTED_OAUTH_ISSUER_URL", SELF_HOSTED_ISSUER_URL
        )
        if allowed_subject is not None:
            self.monkeypatch.setenv("MCP_ALLOWED_SUBJECT", allowed_subject)
        self.monkeypatch.setenv("MCP_REQUIRED_SCOPES", required_scopes)
        self.monkeypatch.setenv(
            "MCP_SELF_HOSTED_OAUTH_CLIENTS_JSON",
            json.dumps(
                [
                    {
                        "client_id": SELF_HOSTED_CLIENT_ID,
                        "redirect_uris": [SELF_HOSTED_REDIRECT_URI],
                        "scopes": ["openid"],
                    }
                ]
            ),
        )
        if include_signing_key:
            self.monkeypatch.setenv(
                "MCP_SELF_HOSTED_OAUTH_SIGNING_KEY",
                self.self_hosted_private_key_pem,
            )

    def configure_legacy_supabase_env(
        self,
        *,
        include_issuer: bool = True,
        allowed_subject: str = "alice",
        required_scopes: str = "openid",
    ) -> None:
        self.clear_all_app_env()
        self.monkeypatch.setenv("STORAGE_BACKEND", "supabase")
        self.monkeypatch.setenv("MCP_PUBLIC_URL", SELF_HOSTED_PUBLIC_URL)
        if include_issuer:
            self.monkeypatch.setenv("SUPABASE_AUTH_ISSUER_URL", MOCK_LEGACY_ISSUER)
        self.monkeypatch.setenv("SUPABASE_AUTH_JWKS_URL", MOCK_LEGACY_JWKS_URL)
        self.monkeypatch.setenv("MCP_ALLOWED_SUBJECT", allowed_subject)
        self.monkeypatch.setenv("MCP_REQUIRED_SCOPES", required_scopes)
        self.monkeypatch.setenv("SUPABASE_PROJECT_URL", MOCK_SUPABASE_ORIGIN)
        self.monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", MOCK_LEGACY_PUBLISHABLE_KEY)
        self.monkeypatch.setenv("SUPABASE_URL", MOCK_SUPABASE_ORIGIN)
        self.monkeypatch.setenv(
            "SUPABASE_SERVICE_ROLE_KEY", MOCK_LEGACY_SERVICE_ROLE_KEY
        )

    def sign_self_hosted_token(
        self,
        *,
        subject: str = "alice",
        issuer: str = SELF_HOSTED_ISSUER_URL,
        audience: str = SELF_HOSTED_PUBLIC_URL,
        scope: str = "openid",
        ttl_seconds: int = 3600,
        private_key: rsa.RSAPrivateKey | None = None,
        kid: str = SELF_HOSTED_KID,
    ) -> str:
        return _sign_jwt(
            private_key or self.self_hosted_private_key,
            kid=kid,
            issuer=issuer,
            audience=audience,
            subject=subject,
            scope=scope,
            now_ts=self.clock.timestamp(),
            ttl_seconds=ttl_seconds,
        )

    def sign_legacy_token(
        self,
        *,
        subject: str = "alice",
        scope: str = "openid",
        ttl_seconds: int = 3600,
    ) -> str:
        # Legacy JWTTokenVerifier validates against real system UTC clock.
        return _sign_jwt(
            self.legacy_private_key,
            kid=MOCK_LEGACY_KID,
            issuer=MOCK_LEGACY_ISSUER,
            audience="authenticated",
            subject=subject,
            scope=scope,
            now_ts=datetime.now(timezone.utc).timestamp(),
            ttl_seconds=ttl_seconds,
        )


@pytest.fixture
def harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ephemeral_pg_cluster: dict[str, Any],
    ephemeral_rsa_keys: tuple[rsa.RSAPrivateKey, str, rsa.RSAPrivateKey],
) -> AcceptanceHarness:
    pg_dsn = ephemeral_pg_cluster["dsn"]
    with connect_postgres(pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "TRUNCATE TABLE "
                + ", ".join(f"public.{table}" for table in ALL_TABLES)
                + " RESTART IDENTITY CASCADE"
            )
        conn.commit()

    work_dir = tmp_path / "workdir"
    work_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(work_dir)

    # Disable real dotenv loading everywhere
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setattr(mhl_config, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setattr(mhl_mcp_config, "load_dotenv", lambda *args, **kwargs: False)

    for key in list(os.environ):
        if any(key.startswith(prefix) for prefix in ENV_PREFIXES_TO_CLEAR):
            monkeypatch.delenv(key, raising=False)

    clock = FrozenClock(FIXED_CLOCK_START)
    # Note: NEVER patch jwt.api_jwt.datetime! Only sync mcp SDK's internal time.time().
    sdk_time_proxy = _SDKTimeProxy(clock)
    monkeypatch.setattr(mcp_token_handler, "time", sdk_time_proxy)
    monkeypatch.setattr(mcp_bearer_auth, "time", sdk_time_proxy)

    self_hosted_key, self_hosted_pem, legacy_key = ephemeral_rsa_keys
    mock_supabase = MockSupabaseServer(
        tables=make_standard_snapshot(),
        legacy_private_key=legacy_key,
    )

    def _route_mock_http(request: httpx.Request) -> httpx.Response:
        origin = f"{request.url.scheme}://{request.url.netloc.decode('ascii')}"
        if origin == MOCK_SUPABASE_ORIGIN:
            return mock_supabase.handle_request(request)
        raise OutboundNetworkBlockedError(
            f"Blocked unmatched outbound HTTP request: {request.method} {request.url}"
        )

    def _blocked_sync_handle(self: Any, request: httpx.Request) -> httpx.Response:
        return _route_mock_http(request)

    async def _blocked_async_handle(self: Any, request: httpx.Request) -> httpx.Response:
        return _route_mock_http(request)

    real_socket_connect = socket.socket.connect
    real_socket_connect_ex = socket.socket.connect_ex

    def _guarded_socket_connect(self: socket.socket, address: Any) -> Any:
        if self.family == socket.AF_UNIX:
            return real_socket_connect(self, address)
        raise OutboundNetworkBlockedError(
            f"Blocked direct socket.connect: family={self.family} address={address!r}"
        )

    def _guarded_socket_connect_ex(self: socket.socket, address: Any) -> Any:
        if self.family == socket.AF_UNIX:
            return real_socket_connect_ex(self, address)
        raise OutboundNetworkBlockedError(
            f"Blocked direct socket.connect_ex: family={self.family} address={address!r}"
        )

    def _blocked_create_connection(*args: Any, **kwargs: Any) -> Any:
        raise OutboundNetworkBlockedError(
            f"Blocked socket.create_connection: args={args!r}"
        )

    async def _blocked_async_create_connection(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise OutboundNetworkBlockedError(
            f"Blocked asyncio.BaseEventLoop.create_connection: args={args!r}"
        )

    async def _blocked_async_create_datagram(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise OutboundNetworkBlockedError(
            f"Blocked asyncio.BaseEventLoop.create_datagram_endpoint: args={args!r}"
        )

    real_sock_connect = asyncio.BaseEventLoop.sock_connect

    async def _guarded_async_sock_connect(
        self: Any, sock: socket.socket, address: Any
    ) -> Any:
        if sock.family == socket.AF_UNIX:
            return await real_sock_connect(self, sock, address)
        raise OutboundNetworkBlockedError(
            f"Blocked asyncio.BaseEventLoop.sock_connect: family={sock.family} address={address!r}"
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _blocked_sync_handle)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", _blocked_async_handle
    )
    monkeypatch.setattr(socket, "create_connection", _blocked_create_connection)
    monkeypatch.setattr(socket.socket, "connect", _guarded_socket_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_socket_connect_ex)
    monkeypatch.setattr(
        asyncio.BaseEventLoop, "create_connection", _blocked_async_create_connection
    )
    monkeypatch.setattr(
        asyncio.BaseEventLoop,
        "create_datagram_endpoint",
        _blocked_async_create_datagram,
    )
    monkeypatch.setattr(
        asyncio.BaseEventLoop, "sock_connect", _guarded_async_sock_connect
    )

    return AcceptanceHarness(
        tmp_path=tmp_path,
        work_dir=work_dir,
        pg_dsn=pg_dsn,
        clock=clock,
        mock_supabase=mock_supabase,
        self_hosted_private_key=self_hosted_key,
        self_hosted_private_key_pem=self_hosted_pem,
        legacy_private_key=legacy_key,
        monkeypatch=monkeypatch,
    )


# ---------------------------------------------------------------------------
# In-process ASGI, real self-hosted OAuth PKCE S256, and MCP JSON-RPC helpers
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _open_asgi_client(app: Any, *, base_url: str = SELF_HOSTED_ORIGIN):
    inner = getattr(app, "app", app)
    router = getattr(inner, "router", None)
    if router is not None and hasattr(router, "lifespan_context"):
        async with router.lifespan_context(inner):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=base_url,
            ) as client:
                yield client
    else:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=base_url,
        ) as client:
            yield client


async def _request_auth_code(
    client: httpx.AsyncClient,
    *,
    code_verifier: str,
    scope: str = "openid",
    state: str = "acceptance-state-1",
    resource: str = SELF_HOSTED_PUBLIC_URL,
) -> str:
    response = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": SELF_HOSTED_CLIENT_ID,
            "redirect_uri": SELF_HOSTED_REDIRECT_URI,
            "code_challenge": _pkce_s256(code_verifier),
            "code_challenge_method": "S256",
            "scope": scope,
            "state": state,
            "resource": resource,
        },
        follow_redirects=False,
    )
    assert response.status_code in (302, 303), (
        f"Expected redirect from /authorize, got {response.status_code}: {response.text}"
    )
    location = response.headers["location"]
    parsed = urlsplit(location)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == SELF_HOSTED_REDIRECT_URI
    query = parse_qs(parsed.query)
    assert query.get("state") == [state]
    assert "code" in query and query["code"][0], f"Missing code in redirect: {location}"
    return query["code"][0]


async def _exchange_auth_code(
    client: httpx.AsyncClient,
    *,
    code: str,
    code_verifier: str,
    resource: str = SELF_HOSTED_PUBLIC_URL,
) -> httpx.Response:
    return await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "client_id": SELF_HOSTED_CLIENT_ID,
            "redirect_uri": SELF_HOSTED_REDIRECT_URI,
            "code": code,
            "code_verifier": code_verifier,
            "resource": resource,
        },
    )


async def _obtain_alice_self_hosted_token(
    client: httpx.AsyncClient,
    *,
    code_verifier: str = "alice-self-hosted-pkce-verifier-entropy-0123456789",
) -> str:
    code = await _request_auth_code(client, code_verifier=code_verifier)
    resp = await _exchange_auth_code(client, code=code, code_verifier=code_verifier)
    assert resp.status_code == 200, f"Token exchange failed: {resp.status_code} {resp.text}"
    token = resp.json().get("access_token")
    assert isinstance(token, str) and token
    return token


async def _mcp_initialize(
    client: httpx.AsyncClient,
    *,
    token: str,
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": "2025-03-26",
    }
    resp = await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "acceptance-client", "version": "1.0"},
            },
        },
    )
    assert resp.status_code == 200, f"MCP initialize failed: {resp.status_code} {resp.text}"
    session_headers: dict[str, str] = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": "2025-03-26",
    }
    session_id = resp.headers.get("mcp-session-id")
    if session_id:
        session_headers["Mcp-Session-Id"] = session_id
    return session_headers


async def _mcp_call_get_health_data(
    client: httpx.AsyncClient,
    *,
    session_headers: dict[str, str],
    authorization: str | None,
    metric: str = "temperature_characteristic",
    start_at: str = QUERY_WINDOW_START,
    end_at: str = QUERY_WINDOW_END,
    request_id: int = 2,
) -> httpx.Response:
    headers = dict(session_headers)
    if authorization is not None:
        headers["Authorization"] = authorization
    return await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {
                "name": "get_health_data",
                "arguments": {
                    "metric": metric,
                    "start_at": start_at,
                    "end_at": end_at,
                },
            },
        },
    )


def _extract_tool_structured_content(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, (
        f"Expected 200 from POST /mcp, got {response.status_code}: {response.text}"
    )
    body = response.json()
    result = body["result"]
    assert result.get("isError") is False, f"Tool returned error: {result}"
    if "structuredContent" in result and isinstance(result["structuredContent"], dict):
        return result["structuredContent"]
    return json.loads(result["content"][0]["text"])


class _SpyPostgresHealthReader:
    """Wraps a real PostgresHealthReader to assert rejected requests never query PG."""

    def __init__(self, inner: PostgresHealthReader) -> None:
        self.inner = inner
        self.query_calls: list[dict[str, Any]] = []

    def query(
        self,
        metric: str,
        *,
        start_at: str,
        end_at: str,
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        self.query_calls.append(
            {"metric": metric, "start_at": start_at, "end_at": end_at, "limit": limit}
        )
        return self.inner.query(
            metric, start_at=start_at, end_at=end_at, limit=limit, offset=offset
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def _migrate_and_enter_self_hosted_mode(harness: AcceptanceHarness) -> None:
    migrate_supabase_to_postgres(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
        page_size=1,
        init_schema=False,
    )
    harness.mock_supabase.close()
    harness.mock_supabase.reset_counters()
    harness.configure_self_hosted_pg_oauth_env()


def _assert_no_health_data_leaked(response: httpx.Response) -> None:
    body = response.text
    for forbidden in ("temperature_characteristic", "36.5", "007", "晨间", "复测"):
        assert forbidden not in body, (
            f"Leaked health data token {forbidden!r} in rejected response"
        )


def _find_lingering_pids_for_path(marker_path: Path) -> list[tuple[int, str]]:
    """Scan /proc for any running process whose cmdline references marker_path."""
    marker = str(marker_path)
    found: list[tuple[int, str]] = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return found
    my_pid = os.getpid()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            raw_cmd = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw_cmd:
            continue
        cmdline = raw_cmd.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        if marker in cmdline:
            found.append((pid, cmdline))
    return found


# ===========================================================================
# Migration, Rollback Integrity & Diff Detection Tests (M01 - M13)
# ===========================================================================


def test_m01_paginated_full_import_matches_source_without_writes(
    harness: AcceptanceHarness,
) -> None:
    """M01: Paginated (1 row/page) full import of A, B and H matches source with zero writes."""
    if os.getenv("MI_HEALTH_LINK_ACCEPTANCE_FORCE_FAIL") == "1":
        pytest.fail("Forced acceptance failure for I01 failure-propagation check")

    snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = snapshot

    result = migrate_supabase_to_postgres(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
        page_size=1,
        init_schema=False,
    )

    assert result["status"] == "completed"
    assert result["tables"]["health_records"] == 2
    assert result["tables"]["heart_rate_samples"] == 1
    assert result["pages"]["health_records"] >= 2
    assert harness.mock_supabase.write_requests == []
    assert harness.mock_supabase.table_page_requests.get("health_records", 0) >= 2
    assert harness.mock_supabase.table_page_requests.get("heart_rate_samples", 0) >= 1

    assert_postgres_matches_snapshot(harness.pg_dsn, snapshot)

    verification = verify_migration(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
    )
    assert verification["ok"] is True
    assert harness.mock_supabase.write_requests == []


def test_m02_empty_source_tables_import_to_queryable_zero_row_postgres(
    harness: AcceptanceHarness,
) -> None:
    """M02: Both source tables empty -> import succeeds and both tables are queryable with 0 rows."""
    empty_snapshot: dict[str, list[dict[str, Any]]] = {
        "health_records": [],
        "heart_rate_samples": [],
    }
    harness.mock_supabase.tables = empty_snapshot

    result = migrate_supabase_to_postgres(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
        page_size=1,
        init_schema=False,
    )

    assert result["status"] == "completed"
    assert result["tables"]["health_records"] == 0
    assert result["tables"]["heart_rate_samples"] == 0
    assert_postgres_matches_snapshot(harness.pg_dsn, empty_snapshot)

    reader = PostgresHealthReader(dsn=harness.pg_dsn)
    hr = reader.query("heart_rate", start_at=QUERY_WINDOW_START, end_at=QUERY_WINDOW_END)
    temp = reader.query(
        "temperature_characteristic",
        start_at=QUERY_WINDOW_START,
        end_at=QUERY_WINDOW_END,
    )
    assert hr["count"] == 0 and hr["records"] == []
    assert temp["count"] == 0 and temp["records"] == []


def test_m03_idempotent_double_import_preserves_rows_and_content(
    harness: AcceptanceHarness,
) -> None:
    """M03: Importing the identical snapshot twice into PostgreSQL is cleanly idempotent."""
    snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = snapshot

    first = migrate_supabase_to_postgres(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
        page_size=1,
        init_schema=False,
    )
    second = migrate_supabase_to_postgres(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
        page_size=1,
        init_schema=False,
    )

    assert first["tables"] == {"health_records": 2, "heart_rate_samples": 1}
    assert second["tables"] == {"health_records": 2, "heart_rate_samples": 1}
    assert harness.mock_supabase.write_requests == []
    assert_postgres_matches_snapshot(harness.pg_dsn, snapshot)


def test_m04_same_batch_different_key_same_source_record_id_no_overwrite(
    harness: AcceptanceHarness,
) -> None:
    """M04: Batch containing A and another valid generic record differing only in key keeps both."""
    record_a = make_record_a()
    record_a_other_key = dict(record_a)
    record_a_other_key["id"] = 103
    record_a_other_key["key"] = "stress"
    record_a_other_key["value"] = {"stress": 25}

    snapshot = {
        "health_records": [record_a, record_a_other_key],
        "heart_rate_samples": [],
    }
    harness.mock_supabase.tables = snapshot

    result = migrate_supabase_to_postgres(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
        page_size=10,
        init_schema=False,
    )

    assert result["tables"]["health_records"] == 2
    assert_postgres_matches_snapshot(harness.pg_dsn, snapshot)


def test_m05_missing_source_record_id_fails_atomically_preserving_existing_a(
    harness: AcceptanceHarness,
) -> None:
    """M05: With A already stored, a batch containing B and a row missing source_record_id rolls back atomically."""
    initial_snapshot = {
        "health_records": [make_record_a()],
        "heart_rate_samples": [],
    }
    harness.mock_supabase.tables = initial_snapshot
    migrate_supabase_to_postgres(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
        page_size=10,
        init_schema=False,
    )

    bad_row = make_record_b()
    bad_row["id"] = 199
    bad_row["source_record_id"] = None
    harness.mock_supabase.tables = {
        "health_records": [make_record_b(), bad_row],
        "heart_rate_samples": [],
    }

    with pytest.raises((psycopg.errors.NotNullViolation, ValueError)) as exc_info:
        migrate_supabase_to_postgres(
            source_url=MOCK_SUPABASE_ORIGIN,
            source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
            target_dsn=harness.pg_dsn,
            tables=ACCEPTED_TABLES,
            page_size=10,
            init_schema=False,
        )

    err_text = str(exc_info.value)
    assert "health_records" in err_text
    assert "source_record_id" in err_text
    assert MOCK_LEGACY_SERVICE_ROLE_KEY not in err_text

    assert_postgres_matches_snapshot(harness.pg_dsn, initial_snapshot)


def test_m06_source_read_503_on_second_page_fails_without_partial_publish(
    harness: AcceptanceHarness,
) -> None:
    """M06: Page 1 succeeds and page 2 persistently returns 503 -> fails during read, rolls back partial data."""
    harness.mock_supabase.tables = make_standard_snapshot()
    harness.mock_supabase.fail_on_page = {("health_records", 1): 503}

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        migrate_supabase_to_postgres(
            source_url=MOCK_SUPABASE_ORIGIN,
            source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
            target_dsn=harness.pg_dsn,
            tables=ACCEPTED_TABLES,
            page_size=1,
            init_schema=False,
        )

    assert exc_info.value.response.status_code == 503
    assert "/rest/v1/health_records" in str(exc_info.value.request.url)
    assert MOCK_LEGACY_SERVICE_ROLE_KEY not in str(exc_info.value)

    with connect_postgres(harness.pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM public.health_records")
            assert cur.fetchone()["cnt"] == 0
            cur.execute("SELECT COUNT(*) AS cnt FROM public.heart_rate_samples")
            assert cur.fetchone()["cnt"] == 0


def test_m07_invalid_postgres_target_path_reports_open_failure(
    harness: AcceptanceHarness,
) -> None:
    """M07: Target PostgreSQL DSN pointing to an invalid socket path/file reports open failure cleanly."""
    not_a_socket_dir = harness.tmp_path / "regular_file_not_socket_dir"
    not_a_socket_dir.write_text("not-a-pg-socket-dir", encoding="utf-8")
    bad_dsn = f"postgresql://postgres@/postgres?host={quote(str(not_a_socket_dir), safe='')}"

    before_workdir = set(harness.work_dir.iterdir())

    with pytest.raises(psycopg.OperationalError) as exc_info:
        migrate_supabase_to_postgres(
            source_url=MOCK_SUPABASE_ORIGIN,
            source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
            target_dsn=bad_dsn,
            tables=ACCEPTED_TABLES,
            page_size=1,
            init_schema=False,
        )

    assert MOCK_LEGACY_SERVICE_ROLE_KEY not in str(exc_info.value)
    assert set(harness.work_dir.iterdir()) == before_workdir
    assert harness.mock_supabase.write_requests == []


def test_m08_diff_check_detects_value_tampering_without_leaking_health_values(
    harness: AcceptanceHarness,
) -> None:
    """M08: Mutating B's value from 36.5 to 36.6 fails diff checks with table/key/value and zero health values."""
    snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = snapshot
    migrate_supabase_to_postgres(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
        page_size=1,
        init_schema=False,
    )

    with connect_postgres(harness.pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE public.health_records SET value = %s::jsonb WHERE source_record_id = 'b'",
                (json.dumps({"v": 36.6}),),
            )
        conn.commit()

    with pytest.raises(SnapshotMismatchError) as exc_info:
        assert_postgres_matches_snapshot(harness.pg_dsn, snapshot)

    message = str(exc_info.value)
    assert "health_records" in message
    assert "'b'" in message
    assert "value" in message
    assert "36.5" not in message
    assert "36.6" not in message

    report = verify_migration(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
    )
    assert report["ok"] is False
    report_json = json.dumps(report, ensure_ascii=False)
    assert "health_records" in report_json
    assert "value" in report_json
    assert "36.5" not in report_json
    assert "36.6" not in report_json


def test_m09_diff_check_detects_missing_record_a(harness: AcceptanceHarness) -> None:
    """M09: Deleting A in PostgreSQL fails diff check reporting missing key a."""
    snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = snapshot
    migrate_supabase_to_postgres(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
        page_size=1,
        init_schema=False,
    )

    with connect_postgres(harness.pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.health_records WHERE source_record_id = 'a'")
        conn.commit()

    with pytest.raises(SnapshotMismatchError) as exc_info:
        assert_postgres_matches_snapshot(harness.pg_dsn, snapshot)

    message = str(exc_info.value)
    assert "health_records" in message
    assert "missing_keys" in message
    assert "'a'" in message

    report = verify_migration(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
    )
    assert report["ok"] is False
    assert report["tables"]["health_records"]["target_count"] == 1


def test_m10_diff_check_detects_extra_record_c(harness: AcceptanceHarness) -> None:
    """M10: Inserting extra key c in PostgreSQL fails diff check reporting extra key c."""
    snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = snapshot
    migrate_supabase_to_postgres(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
        page_size=1,
        init_schema=False,
    )

    with connect_postgres(harness.pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.health_records (
                    source, key, source_record_id, measured_at,
                    source_updated_at, sid, zone_name, zone_offset, value, metrics
                ) VALUES (%s, %s, %s, %s::timestamptz, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                """,
                (
                    "xiaomi",
                    "temperature_characteristic",
                    "c",
                    "2026-01-01T02:00:00Z",
                    None,
                    None,
                    "Asia/Shanghai",
                    28800,
                    json.dumps({"v": 37.0}),
                    json.dumps({}),
                ),
            )
        conn.commit()

    with pytest.raises(SnapshotMismatchError) as exc_info:
        assert_postgres_matches_snapshot(harness.pg_dsn, snapshot)

    message = str(exc_info.value)
    assert "health_records" in message
    assert "extra_keys" in message
    assert "'c'" in message

    report = verify_migration(
        source_url=MOCK_SUPABASE_ORIGIN,
        source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
        target_dsn=harness.pg_dsn,
        tables=ACCEPTED_TABLES,
    )
    assert report["ok"] is False
    assert report["tables"]["health_records"]["target_count"] == 3


def test_m11_unexpected_416_without_total_rejects_and_rolls_back(
    harness: AcceptanceHarness,
) -> None:
    """M11: Page 1 without Content-Range total followed by 416 without total must fail and roll back."""
    harness.mock_supabase.tables = make_standard_snapshot()
    harness.mock_supabase.omit_content_range_total = True
    harness.mock_supabase.custom_page_responses = {
        ("health_records", 1): httpx.Response(
            416,
            json={"message": "Unexpected 416 without total"},
            headers={"Content-Range": "*/*"},
        )
    }

    with pytest.raises((RuntimeError, ValueError, httpx.HTTPStatusError)):
        migrate_supabase_to_postgres(
            source_url=MOCK_SUPABASE_ORIGIN,
            source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
            target_dsn=harness.pg_dsn,
            tables=ACCEPTED_TABLES,
            page_size=1,
            init_schema=False,
        )

    with connect_postgres(harness.pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM public.health_records")
            assert cur.fetchone()["cnt"] == 0


def test_m12_non_list_page_payload_rejects_and_rolls_back(
    harness: AcceptanceHarness,
) -> None:
    """M12: Page 1 without Content-Range total followed by 200 non-list JSON must fail and roll back."""
    harness.mock_supabase.tables = make_standard_snapshot()
    harness.mock_supabase.omit_content_range_total = True
    harness.mock_supabase.custom_page_responses = {
        ("health_records", 1): httpx.Response(
            200,
            json={"error": "corrupted_non_list_payload"},
        )
    }

    with pytest.raises((RuntimeError, ValueError, TypeError)):
        migrate_supabase_to_postgres(
            source_url=MOCK_SUPABASE_ORIGIN,
            source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
            target_dsn=harness.pg_dsn,
            tables=ACCEPTED_TABLES,
            page_size=1,
            init_schema=False,
        )

    with connect_postgres(harness.pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM public.health_records")
            assert cur.fetchone()["cnt"] == 0


def test_m13_later_table_failure_does_not_advance_earlier_table_sequence(
    harness: AcceptanceHarness,
) -> None:
    """M13: Failure on heart_rate_samples after health_records staged must roll back rows AND keep health_records_id_seq un-advanced."""
    harness.mock_supabase.tables = make_standard_snapshot()
    harness.mock_supabase.fail_on_page = {("heart_rate_samples", 0): 503}

    with connect_postgres(harness.pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT last_value, is_called FROM public.health_records_id_seq"
            )
            seq_before = dict(cur.fetchone())

    with pytest.raises(httpx.HTTPStatusError):
        migrate_supabase_to_postgres(
            source_url=MOCK_SUPABASE_ORIGIN,
            source_key=MOCK_LEGACY_SERVICE_ROLE_KEY,
            target_dsn=harness.pg_dsn,
            tables=ACCEPTED_TABLES,
            page_size=1,
            init_schema=False,
        )

    with connect_postgres(harness.pg_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM public.health_records")
            assert cur.fetchone()["cnt"] == 0
            cur.execute(
                "SELECT last_value, is_called FROM public.health_records_id_seq"
            )
            seq_after = dict(cur.fetchone())

    assert seq_after == seq_before, (
        f"Earlier table sequence was advanced despite rollback: before={seq_before} after={seq_after}"
    )


# ===========================================================================
# Supabase-Free PostgreSQL App + Real Self-Hosted OAuth / stdio (L01 - L05)
# ===========================================================================


def test_l01_self_hosted_cold_start_health_and_network_guard_without_supabase(
    harness: AcceptanceHarness,
) -> None:
    """L01: Cold-start PG + real self-hosted OAuth app returns /health ok with 0 Supabase requests and blocks raw/async outbound."""
    _migrate_and_enter_self_hosted_mode(harness)

    with pytest.raises(OutboundNetworkBlockedError):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.connect(("1.1.1.1", 443))
        finally:
            sock.close()
    with pytest.raises(OutboundNetworkBlockedError):
        socket.create_connection(("1.1.1.1", 443), timeout=1.0)
    with pytest.raises(OutboundNetworkBlockedError):
        httpx.get("https://unmocked.example.invalid/ping")

    async def run() -> None:
        with pytest.raises(OutboundNetworkBlockedError):
            await asyncio.open_connection("1.1.1.1", 443)
        with pytest.raises(OutboundNetworkBlockedError):
            async with httpx.AsyncClient() as c:
                await c.get("https://unmocked.example.invalid/ping")

        settings = load_self_hosted_oauth_settings()
        app = create_self_hosted_oauth_mcp_app(
            settings,
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app) as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            meta = await client.get("/.well-known/oauth-protected-resource/mcp")
            assert meta.status_code == 200
            assert meta.json()["authorization_servers"] == [SELF_HOSTED_ISSUER_URL]

    asyncio.run(run())
    assert harness.mock_supabase.rest_read_requests == []
    assert harness.mock_supabase.jwks_requests == []


def test_l02_self_hosted_oauth_pkce_flow_and_get_health_data_matches_legacy(
    harness: AcceptanceHarness,
) -> None:
    """L02: alice completes REAL in-process OAuth PKCE S256 flow under unified fixed clock and matches legacy query."""
    legacy_reader = NormalizedHealthReader(
        MOCK_SUPABASE_ORIGIN,
        MOCK_LEGACY_SERVICE_ROLE_KEY,
    )
    legacy_baseline = legacy_reader.query(
        "temperature_characteristic",
        start_at=QUERY_WINDOW_START,
        end_at=QUERY_WINDOW_END,
    )
    assert legacy_baseline["count"] == 2

    _migrate_and_enter_self_hosted_mode(harness)

    async def run() -> dict[str, Any]:
        settings = load_self_hosted_oauth_settings()
        app = create_self_hosted_oauth_mcp_app(
            settings,
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app) as client:
            access_token = await _obtain_alice_self_hosted_token(client)
            session_headers = await _mcp_initialize(client, token=access_token)
            resp = await _mcp_call_get_health_data(
                client,
                session_headers=session_headers,
                authorization=f"Bearer {access_token}",
                metric="temperature_characteristic",
                start_at=QUERY_WINDOW_START,
                end_at=QUERY_WINDOW_END,
                request_id=42,
            )
            return _extract_tool_structured_content(resp)

    pg_result = asyncio.run(run())
    assert pg_result["count"] == 2
    assert [r["source_record_id"] for r in pg_result["records"]] == ["a", "b"]
    assert_query_results_match("temperature_characteristic", pg_result, legacy_baseline)
    assert harness.mock_supabase.rest_read_requests == []
    assert harness.mock_supabase.jwks_requests == []


def test_l03_restart_reauthorize_and_stdio_query_heart_rate_without_supabase(
    harness: AcceptanceHarness,
) -> None:
    """L03: After restart, re-authorize over HTTP and also query via local stdio -> only H (bpm=72), 0 Supabase."""
    _migrate_and_enter_self_hosted_mode(harness)

    async def run_http() -> dict[str, Any]:
        app1 = create_self_hosted_oauth_mcp_app(
            load_self_hosted_oauth_settings(),
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app1) as client1:
            assert (await client1.get("/health")).status_code == 200
        del app1

        app2 = create_self_hosted_oauth_mcp_app(
            load_self_hosted_oauth_settings(),
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app2) as client2:
            access_token = await _obtain_alice_self_hosted_token(
                client2,
                code_verifier="alice-reauth-pkce-verifier-after-restart-9876543210",
            )
            session_headers = await _mcp_initialize(client2, token=access_token)
            resp = await _mcp_call_get_health_data(
                client2,
                session_headers=session_headers,
                authorization=f"Bearer {access_token}",
                metric="heart_rate",
                start_at=QUERY_WINDOW_START,
                end_at=QUERY_WINDOW_END,
            )
            return _extract_tool_structured_content(resp)

    http_result = asyncio.run(run_http())
    assert http_result["metric"] == "heart_rate"
    assert http_result["count"] == 1
    assert http_result["records"][0]["bpm"] == 72
    assert _parse_iso_instant(http_result["records"][0]["measured_at"]) == _parse_iso_instant(
        "2026-01-01T00:30:00Z"
    )

    # Also verify local stdio mode operates with ZERO SUPABASE_* and ZERO OAuth vars
    harness.clear_all_app_env()
    harness.monkeypatch.setenv("STORAGE_BACKEND", "postgres")
    harness.monkeypatch.setenv("DATABASE_URL", harness.pg_dsn)
    from mcp import Client as MCPInProcessClient

    async def run_stdio_inprocess() -> dict[str, Any]:
        server = create_stdio_mcp_server()
        async with MCPInProcessClient(server, raise_exceptions=True) as client:
            res = await client.call_tool(
                "get_health_data",
                {
                    "metric": "heart_rate",
                    "start_at": QUERY_WINDOW_START,
                    "end_at": QUERY_WINDOW_END,
                },
            )
            assert res.is_error is False
            assert res.structured_content is not None
            return res.structured_content

    stdio_result = asyncio.run(run_stdio_inprocess())
    assert stdio_result["count"] == 1
    assert stdio_result["records"][0]["bpm"] == 72
    assert harness.mock_supabase.rest_read_requests == []
    assert harness.mock_supabase.jwks_requests == []


def test_l04_self_hosted_authorized_query_next_day_returns_empty_records(
    harness: AcceptanceHarness,
) -> None:
    """L04: Authorized query for next day same hour succeeds with empty record set."""
    _migrate_and_enter_self_hosted_mode(harness)

    async def run() -> dict[str, Any]:
        app = create_self_hosted_oauth_mcp_app(
            load_self_hosted_oauth_settings(),
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app) as client:
            access_token = await _obtain_alice_self_hosted_token(client)
            session_headers = await _mcp_initialize(client, token=access_token)
            resp = await _mcp_call_get_health_data(
                client,
                session_headers=session_headers,
                authorization=f"Bearer {access_token}",
                metric="temperature_characteristic",
                start_at=NEXT_DAY_WINDOW_START,
                end_at=NEXT_DAY_WINDOW_END,
            )
            return _extract_tool_structured_content(resp)

    result = asyncio.run(run())
    assert result["metric"] == "temperature_characteristic"
    assert result["count"] == 0
    assert result["records"] == []


def test_l05_self_hosted_missing_signing_key_or_pg_config_fails_closed(
    harness: AcceptanceHarness,
) -> None:
    """L05: Missing signing key (with no alternative key source) or missing DATABASE_URL fails closed."""
    _migrate_and_enter_self_hosted_mode(harness)

    # 1. Missing signing key (neither MCP_SELF_HOSTED_OAUTH_SIGNING_KEY nor *_FILE)
    harness.configure_self_hosted_pg_oauth_env(include_signing_key=False)
    with pytest.raises(SelfHostedOAuthConfigError) as exc_info:
        load_self_hosted_oauth_settings()
    msg = str(exc_info.value).lower()
    assert any(word in msg for word in ("signing", "key", "oauth"))

    # 2. STORAGE_BACKEND=postgres without DATABASE_URL must fail closed (never fall back to Supabase)
    harness.configure_self_hosted_pg_oauth_env(include_database_url=False)
    with pytest.raises(ValueError, match="DATABASE_URL"):
        resolve_storage_backend(mhl_config.load_settings())


# ===========================================================================
# Authorization Rejection & Real PKCE Security Tests (A01 - A11)
# ===========================================================================


def _run_protected_rejection_case(
    harness: AcceptanceHarness,
    *,
    authorization_builder: Any,
    expected_statuses: tuple[int, ...] = (401,),
    require_bearer_challenge: bool = False,
) -> httpx.Response:
    _migrate_and_enter_self_hosted_mode(harness)
    spy_reader = _SpyPostgresHealthReader(PostgresHealthReader(dsn=harness.pg_dsn))

    async def run() -> httpx.Response:
        settings = load_self_hosted_oauth_settings()
        app = create_self_hosted_oauth_mcp_app(
            settings,
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
            health_reader=spy_reader,
        )
        async with _open_asgi_client(app) as client:
            good_token = await _obtain_alice_self_hosted_token(client)
            session_headers = await _mcp_initialize(client, token=good_token)
            auth_header = authorization_builder(good_token)
            return await _mcp_call_get_health_data(
                client,
                session_headers=session_headers,
                authorization=auth_header,
                metric="temperature_characteristic",
                start_at=QUERY_WINDOW_START,
                end_at=QUERY_WINDOW_END,
            )

    response = asyncio.run(run())
    assert response.status_code in expected_statuses, (
        f"Expected status in {expected_statuses}, got {response.status_code}: {response.text}"
    )
    if require_bearer_challenge:
        www_auth = response.headers.get("www-authenticate", "")
        assert "bearer" in www_auth.lower(), (
            f"Expected Bearer challenge in WWW-Authenticate, got: {www_auth!r}"
        )
    assert spy_reader.query_calls == [], (
        f"Rejected request entered PostgreSQL health reader: {spy_reader.query_calls}"
    )
    _assert_no_health_data_leaked(response)
    assert harness.mock_supabase.jwks_requests == []
    assert harness.mock_supabase.rest_read_requests == []
    return response


def test_a01_missing_authorization_header_returns_401_with_bearer_challenge(
    harness: AcceptanceHarness,
) -> None:
    """A01: Missing Authorization header returns HTTP 401 with Bearer WWW-Authenticate challenge."""
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: None,
        expected_statuses=(401,),
        require_bearer_challenge=True,
    )


def test_a02_invalid_bearer_string_returns_401(harness: AcceptanceHarness) -> None:
    """A02: Garbage Bearer token string returns HTTP 401."""
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: "Bearer not-a-valid-jwt-token",
        expected_statuses=(401,),
    )


def test_a03_expired_self_hosted_token_returns_401_under_unified_clock(
    harness: AcceptanceHarness,
) -> None:
    """A03: Advancing unified injected clock expires real issued token -> HTTP 401 and direct verify_token returns None (without patching PyJWT)."""
    issued_holder: list[str] = []

    def _expire_good_token(good_token: str) -> str:
        issued_holder.append(good_token)
        harness.clock.advance(seconds=3601)
        return f"Bearer {good_token}"

    _run_protected_rejection_case(
        harness,
        authorization_builder=_expire_good_token,
        expected_statuses=(401,),
    )

    # Independently verify SelfHostedOAuthProvider.verify_token honors unified clock directly
    settings = load_self_hosted_oauth_settings()
    provider = SelfHostedOAuthProvider(settings, clock=harness.clock.timestamp)
    assert asyncio.run(provider.verify_token(issued_holder[0])) is None


def test_a04_tampered_self_hosted_token_returns_401(harness: AcceptanceHarness) -> None:
    """A04: Tampered self-hosted access token returns HTTP 401."""

    def _tamper(good_token: str) -> str:
        parts = good_token.split(".")
        assert len(parts) == 3
        sig = parts[2]
        flipped = "A" if sig[-1] != "A" else "B"
        return f"Bearer {parts[0]}.{parts[1]}.{sig[:-1]}{flipped}"

    _run_protected_rejection_case(
        harness,
        authorization_builder=_tamper,
        expected_statuses=(401,),
    )


def test_a05_wrong_issuer_token_returns_401(harness: AcceptanceHarness) -> None:
    """A05: Token issued by another issuer returns HTTP 401."""
    other_issuer_token = harness.sign_self_hosted_token(
        issuer="https://rogue-issuer.example.test",
    )
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: f"Bearer {other_issuer_token}",
        expected_statuses=(401,),
    )


def test_a06_wrong_audience_resource_token_returns_401(
    harness: AcceptanceHarness,
) -> None:
    """A06: Token targeting a different resource/audience returns HTTP 401."""
    other_resource_token = harness.sign_self_hosted_token(
        audience="https://other-resource.example.test/mcp",
    )
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: f"Bearer {other_resource_token}",
        expected_statuses=(401,),
    )


def test_a07_disallowed_subject_bob_rejected(harness: AcceptanceHarness) -> None:
    """A07: Token with subject=bob is rejected with HTTP 401 or 403."""
    bob_token = harness.sign_self_hosted_token(subject="bob")
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: f"Bearer {bob_token}",
        expected_statuses=(401, 403),
    )


def test_a08_missing_openid_scope_rejected(harness: AcceptanceHarness) -> None:
    """A08: Valid subject missing required openid scope is rejected with HTTP 403 or 401."""
    no_openid_token = harness.sign_self_hosted_token(subject="alice", scope="profile")
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: f"Bearer {no_openid_token}",
        expected_statuses=(403, 401),
    )


def test_a09_legacy_valid_token_rejected_in_self_hosted_mode_without_legacy_jwks_lookup(
    harness: AcceptanceHarness,
) -> None:
    """A09: Valid legacy Supabase token is rejected with 401 in self-hosted mode with 0 legacy JWKS calls."""
    legacy_token = harness.sign_legacy_token(subject="alice", scope="openid")
    _run_protected_rejection_case(
        harness,
        authorization_builder=lambda _good: f"Bearer {legacy_token}",
        expected_statuses=(401,),
    )
    assert harness.mock_supabase.jwks_requests == []


def test_a10_wrong_pkce_verifier_returns_400_invalid_grant_on_real_issuer(
    harness: AcceptanceHarness,
) -> None:
    """A10: Exchanging an authorization code with the wrong PKCE verifier on the REAL /token returns 400 invalid_grant."""
    _migrate_and_enter_self_hosted_mode(harness)

    async def run() -> httpx.Response:
        app = create_self_hosted_oauth_mcp_app(
            load_self_hosted_oauth_settings(),
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app) as client:
            code = await _request_auth_code(
                client,
                code_verifier="good-pkce-verifier-value-for-a10-test-0123456789",
            )
            return await _exchange_auth_code(
                client,
                code=code,
                code_verifier="wrong-pkce-verifier-value-for-a10-test-9876543210",
            )

    resp = asyncio.run(run())
    assert resp.status_code == 400
    payload = resp.json()
    assert payload.get("error") == "invalid_grant"
    assert "access_token" not in payload


def test_a11_reused_authorization_code_returns_400_invalid_grant_on_real_issuer(
    harness: AcceptanceHarness,
) -> None:
    """A11: Replaying an already-redeemed authorization code on the REAL /token returns 400 invalid_grant."""
    _migrate_and_enter_self_hosted_mode(harness)

    async def run() -> tuple[httpx.Response, httpx.Response]:
        app = create_self_hosted_oauth_mcp_app(
            load_self_hosted_oauth_settings(),
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        verifier = "single-use-pkce-verifier-for-a11-test-0123456789"
        async with _open_asgi_client(app) as client:
            code = await _request_auth_code(client, code_verifier=verifier)
            first = await _exchange_auth_code(client, code=code, code_verifier=verifier)
            second = await _exchange_auth_code(client, code=code, code_verifier=verifier)
            return first, second

    first_resp, second_resp = asyncio.run(run())
    assert first_resp.status_code == 200
    assert first_resp.json().get("access_token")

    assert second_resp.status_code == 400
    payload = second_resp.json()
    assert payload.get("error") == "invalid_grant"
    assert "access_token" not in payload


# ===========================================================================
# Legacy Rollback & Standalone Runner Tests (R01 - R03, I01)
# ===========================================================================


def test_r01_rollback_to_legacy_supabase_mode_reads_mock_source_and_keeps_postgres_intact(
    harness: AcceptanceHarness,
) -> None:
    """R01: After self-hosted PG query succeeds, rolling back to legacy Supabase reads mock source (A only) while PG keeps A, B, H."""
    full_snapshot = make_standard_snapshot()
    harness.mock_supabase.tables = full_snapshot
    _migrate_and_enter_self_hosted_mode(harness)

    async def run_self_hosted() -> dict[str, Any]:
        app = create_self_hosted_oauth_mcp_app(
            load_self_hosted_oauth_settings(),
            clock=harness.clock.timestamp,
            identity_resolver=lambda _params: "alice",
        )
        async with _open_asgi_client(app) as client:
            token = await _obtain_alice_self_hosted_token(client)
            session_headers = await _mcp_initialize(client, token=token)
            resp = await _mcp_call_get_health_data(
                client,
                session_headers=session_headers,
                authorization=f"Bearer {token}",
                metric="temperature_characteristic",
            )
            return _extract_tool_structured_content(resp)

    pg_result = asyncio.run(run_self_hosted())
    assert pg_result["count"] == 2

    # Roll back to legacy Supabase env with mock source serving ONLY A
    harness.mock_supabase.open_legacy(
        tables={
            "health_records": [make_record_a()],
            "heart_rate_samples": [],
        }
    )
    harness.mock_supabase.reset_counters()
    harness.configure_legacy_supabase_env(allowed_subject="alice")
    legacy_token = harness.sign_legacy_token(subject="alice", scope="openid")

    async def run_legacy() -> dict[str, Any]:
        legacy_app = create_mcp_app(load_mcp_settings())
        async with _open_asgi_client(legacy_app) as client:
            session_headers = await _mcp_initialize(client, token=legacy_token)
            resp = await _mcp_call_get_health_data(
                client,
                session_headers=session_headers,
                authorization=f"Bearer {legacy_token}",
                metric="temperature_characteristic",
            )
            return _extract_tool_structured_content(resp)

    legacy_result = asyncio.run(run_legacy())
    assert len(harness.mock_supabase.jwks_requests) >= 1
    assert len(harness.mock_supabase.rest_read_requests) >= 1
    assert legacy_result["count"] == 1
    assert [r["source_record_id"] for r in legacy_result["records"]] == ["a"]

    assert_postgres_matches_snapshot(harness.pg_dsn, full_snapshot)


def test_r02_legacy_missing_supabase_issuer_fails_without_local_or_anonymous_fallback(
    harness: AcceptanceHarness,
) -> None:
    """R02: Legacy mode missing SUPABASE_AUTH_ISSUER_URL fails explicitly without fallback."""
    harness.configure_legacy_supabase_env(include_issuer=False)

    with pytest.raises(ValueError) as exc_info:
        load_mcp_settings()

    assert "SUPABASE_AUTH_ISSUER_URL" in str(exc_info.value)


def test_r03_legacy_invalid_token_returns_401_without_rest_reads(
    harness: AcceptanceHarness,
) -> None:
    """R03: Legacy protected MCP query with invalid token returns HTTP 401 with 0 Supabase REST reads."""
    harness.mock_supabase.open_legacy(make_standard_snapshot())
    harness.mock_supabase.reset_counters()
    harness.configure_legacy_supabase_env(allowed_subject="alice")

    async def run() -> httpx.Response:
        legacy_app = create_mcp_app(load_mcp_settings())
        async with _open_asgi_client(legacy_app) as client:
            return await _mcp_call_get_health_data(
                client,
                session_headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2025-03-26",
                },
                authorization="Bearer invalid-legacy-token",
                metric="temperature_characteristic",
            )

    response = asyncio.run(run())
    assert response.status_code == 401
    assert harness.mock_supabase.rest_read_requests == []
    _assert_no_health_data_leaked(response)


def test_i01_standalone_suite_runs_twice_cleanly_and_propagates_failure() -> None:
    """I01: Outer runner executes all 32 business tests twice cleanly, checks temp dirs & child processes after every run, and fails non-zero on assertion failure."""
    assert os.getenv("_MI_HEALTH_LINK_I01_INNER") != "1", (
        "Prevent recursive I01 execution"
    )

    repo_root = Path(__file__).resolve().parents[1]
    suite_file = Path(__file__).resolve()
    env_before = dict(os.environ)

    with tempfile.TemporaryDirectory(prefix="mhl_i01_") as iso_root_str:
        iso_root = Path(iso_root_str)
        clean_home = iso_root / "h"
        clean_tmp = iso_root / "t"
        clean_home.mkdir()
        clean_tmp.mkdir()

        clean_env: dict[str, str] = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(clean_home),
            "TMPDIR": str(clean_tmp),
            "TEMP": str(clean_tmp),
            "TMP": str(clean_tmp),
            "PYTHONPATH": str(repo_root / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "_MI_HEALTH_LINK_I01_INNER": "1",
        }

        def _assert_run_clean(run_basetemp: Path, label: str) -> None:
            lingering = _find_lingering_pids_for_path(run_basetemp)
            assert lingering == [], f"{label}: lingering background processes: {lingering}"

            for root in (run_basetemp, clean_tmp, clean_home):
                if not root.exists():
                    continue
                assert list(root.rglob("postmaster.pid")) == [], (
                    f"{label}: leftover postmaster.pid in {root}"
                )
                assert list(root.rglob("PG_VERSION")) == [], (
                    f"{label}: leftover PostgreSQL data dir in {root}"
                )
                assert list(root.rglob(".s.PGSQL.*")) == [], (
                    f"{label}: leftover PostgreSQL socket in {root}"
                )
                assert list(root.rglob("*.sqlite*")) == [], (
                    f"{label}: leftover sqlite file in {root}"
                )
                assert list(root.rglob("*.db")) == [], (
                    f"{label}: leftover db file in {root}"
                )

            if run_basetemp.exists():
                shutil.rmtree(run_basetemp)

        def _run_subprocess(
            run_basetemp: Path,
            *,
            k_expr: str,
            extra_env: dict[str, str] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            env = {**clean_env, **(extra_env or {})}
            cmd = [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-o",
                "addopts=",
                f"--basetemp={run_basetemp}",
                "-k",
                k_expr,
                str(suite_file),
            ]
            return subprocess.run(
                cmd,
                cwd=str(clean_home),
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )

        basetemp_1 = clean_tmp / "r1"
        run1 = _run_subprocess(basetemp_1, k_expr="not test_i01_")
        assert run1.returncode == 0, (
            f"Standalone acceptance run 1 failed (exit={run1.returncode}):\n{run1.stdout}\n{run1.stderr}"
        )
        m1 = re.search(r"(\d+)\s+passed", run1.stdout)
        assert m1 is not None and int(m1.group(1)) == 32, f"Unexpected run 1 summary: {run1.stdout}"
        _assert_run_clean(basetemp_1, "run1")

        basetemp_2 = clean_tmp / "r2"
        run2 = _run_subprocess(basetemp_2, k_expr="not test_i01_")
        assert run2.returncode == 0, (
            f"Standalone acceptance run 2 failed (exit={run2.returncode}):\n{run2.stdout}\n{run2.stderr}"
        )
        m2 = re.search(r"(\d+)\s+passed", run2.stdout)
        assert m2 is not None and int(m2.group(1)) == 32, f"Unexpected run 2 summary: {run2.stdout}"
        _assert_run_clean(basetemp_2, "run2")

        basetemp_fail = clean_tmp / "rf"
        fail_run = _run_subprocess(
            basetemp_fail,
            k_expr="test_m01_",
            extra_env={"MI_HEALTH_LINK_ACCEPTANCE_FORCE_FAIL": "1"},
        )
        assert fail_run.returncode != 0, (
            f"Expected non-zero exit code on forced assertion failure:\n{fail_run.stdout}"
        )
        _assert_run_clean(basetemp_fail, "forced-fail-run")

        assert list(clean_tmp.iterdir()) == []
        assert list(clean_home.iterdir()) == []
        assert _find_lingering_pids_for_path(iso_root) == []
        assert dict(os.environ) == env_before

"""Independent acceptance tests for Mi Health Link Docker updates.

Covers all 45 approved specification examples (M01-M09, V01-V12, I01-I07,
B01-B05, R01-R06, P01-P06) in isolated per-test temporary environments using
synthetic data, virtual clocks, and offline test doubles.

Design invariants:
- Drives the real host updater (`deploy/mi-health-link-update.py`) and parses
  the real `.github/workflows/docker.yml` workflow offline.
- Thin adapter translates inputs/outputs only; test doubles NEVER implement
  version selection, compatibility judgment, upgrade, or rollback logic.
- Never reads real `.env`, credentials, live databases, `/var/run/docker.sock`,
  or external networks; never triggers Actions, pushes, or commits.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import errno
import fnmatch
import hashlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
from types import ModuleType
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request

import pytest


# ---------------------------------------------------------------------------
# Spec constants & synthetic baseline values
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
UPDATER_SCRIPT_PATH = REPO_ROOT / "deploy" / "mi-health-link-update.py"
DOCKER_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "docker.yml"
RELEASE_TOOLS_PATH = REPO_ROOT / "scripts" / "release_tools.py"

OFFICIAL_REPO = "alotofganlan/mi-health-link"
OFFICIAL_IMAGE = "ghcr.io/alotofganlan/mi-health-link"
OFFICIAL_MANIFEST_NAME = "mi-health-link-update.json"

DIGEST_A = "sha256:" + ("a" * 64)
DIGEST_B = "sha256:" + ("b" * 64)
DIGEST_C = "sha256:" + ("c" * 64)
DIGEST_069 = "sha256:" + ("1" * 64)
DIGEST_0610 = "sha256:" + ("2" * 64)
DIGEST_070RC1 = "sha256:" + ("3" * 64)
DIGEST_071 = "sha256:" + ("4" * 64)
DIGEST_059 = "sha256:" + ("5" * 64)

DEFAULT_CURRENT_VERSION = "0.6.0"
DEFAULT_CANDIDATE_VERSION = "0.6.1"
DEFAULT_SCHEMA_VERSION = 3
DEFAULT_RECORD_ID = 42
DEFAULT_RECORD_STEPS = 1234

# Synthetic secrets (never real credentials; must NEVER leak into any output/log).
SYNTH_XIAOMI_PASS_TOKEN = "synth_xiaomi_pass_token_secret_9911"
SYNTH_XIAOMI_SERVICE_TOKEN = "synth_xiaomi_service_token_secret_8822"
SYNTH_PG_ADMIN_PASSWORD = "synth_pg_admin_password_secret_7733"
SYNTH_PG_APP_PASSWORD = "synth_pg_app_password_secret_7744"
SYNTH_NTFY_TOKEN = "synth_ntfy_bearer_secret_6655"
ALL_SYNTH_SECRETS: tuple[str, ...] = (
    SYNTH_XIAOMI_PASS_TOKEN,
    SYNTH_XIAOMI_SERVICE_TOKEN,
    SYNTH_PG_ADMIN_PASSWORD,
    SYNTH_PG_APP_PASSWORD,
    SYNTH_NTFY_TOKEN,
)

ENV_PREFIXES_TO_SCRUB: tuple[str, ...] = (
    "MI_HEALTH_",
    "DATABASE_",
    "MIGRATION_DATABASE_",
    "POSTGRES_",
    "STORAGE_",
    "SUPABASE_",
    "XIAOMI_",
    "MCP_",
    "KEYCLOAK_",
    "SYNC_",
    "WAKE_",
    "SLACK_",
    "NIGHTSCOUT_",
    "DOCKER_",
    "GITHUB_",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

PROTECTED_INFRA_SERVICES: frozenset[str] = frozenset(
    {"postgres", "keycloak-db", "keycloak"}
)


def _load_updater_module() -> ModuleType:
    assert UPDATER_SCRIPT_PATH.is_file(), (
        f"Missing real updater entrypoint at {UPDATER_SCRIPT_PATH}"
    )
    spec = importlib.util.spec_from_file_location(
        "mi_health_link_docker_updater_under_test", UPDATER_SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_path(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


# ---------------------------------------------------------------------------
# Strict per-test environment & network isolation fixture
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_acceptance_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scrub host env vars and block accidental real network calls in-process."""
    for key in list(os.environ):
        if any(key.startswith(prefix) for prefix in ENV_PREFIXES_TO_SCRUB):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    def _forbid_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "Acceptance tests must remain strictly offline (attempted live network I/O)"
        )

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_network)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _forbid_network)


# ---------------------------------------------------------------------------
# Virtual clock
# ---------------------------------------------------------------------------


class VirtualClock:
    """Deterministic virtual clock for deadline & heartbeat tests."""

    def __init__(
        self,
        *,
        monotonic_start: float = 10_000.0,
        wall_start: float = 1_780_272_000.0,  # 2026-06-01T00:00:00Z
    ) -> None:
        self._mono = float(monotonic_start)
        self._wall = float(wall_start)
        self.sleep_history: list[float] = []

    def monotonic(self) -> float:
        return self._mono

    def wall(self) -> float:
        return self._wall

    def sleep(self, seconds: float) -> None:
        dt = max(0.0, float(seconds))
        self.sleep_history.append(dt)
        self._mono += dt
        self._wall += dt

    def advance(self, seconds: float) -> None:
        dt = max(0.0, float(seconds))
        self._mono += dt
        self._wall += dt


# ---------------------------------------------------------------------------
# Synthetic PostgreSQL database & /data volume doubles
# ---------------------------------------------------------------------------


PGDMP_MAGIC = b"PGDMP\x00"


class SyntheticDatabase:
    """Offline synthetic PostgreSQL store serialized to a per-test temp file."""

    def __init__(self, state_file: Path, *, blank: bool = False) -> None:
        self.state_file = state_file
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        if blank:
            self._write(
                {
                    "initialized": False,
                    "schema_version": 0,
                    "columns": [],
                    "records": {},
                }
            )
        else:
            self._write(
                {
                    "initialized": True,
                    "schema_version": DEFAULT_SCHEMA_VERSION,
                    "columns": ["id", "steps", "measured_at"],
                    "records": {
                        str(DEFAULT_RECORD_ID): {
                            "id": DEFAULT_RECORD_ID,
                            "steps": DEFAULT_RECORD_STEPS,
                            "measured_at": "2026-05-31T23:00:00Z",
                        }
                    },
                }
            )

    def _read(self) -> dict[str, Any]:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def _write(self, payload: Mapping[str, Any]) -> None:
        self.state_file.write_text(
            json.dumps(payload, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )

    @property
    def schema_version(self) -> int:
        return int(self._read()["schema_version"])

    def get_record(self, record_id: int = DEFAULT_RECORD_ID) -> dict[str, Any] | None:
        rec = self._read()["records"].get(str(record_id))
        return dict(rec) if isinstance(rec, dict) else None

    def set_steps(self, steps: int, record_id: int = DEFAULT_RECORD_ID) -> None:
        data = self._read()
        data["records"][str(record_id)]["steps"] = int(steps)
        self._write(data)

    def snapshot_hash(self) -> str:
        return _sha256_bytes(_canonical_json_bytes(self._read()))

    def dump_bytes(self) -> bytes:
        return PGDMP_MAGIC + _canonical_json_bytes(self._read())

    @staticmethod
    def parse_dump(raw: bytes) -> dict[str, Any]:
        if not raw or not raw.startswith(PGDMP_MAGIC):
            raise ValueError("missing PGDMP header")
        payload = json.loads(raw[len(PGDMP_MAGIC) :].decode("utf-8"))
        if not isinstance(payload, dict) or not payload.get("initialized"):
            raise ValueError("dump payload is empty or uninitialized")
        if "records" not in payload or "schema_version" not in payload:
            raise ValueError("dump payload missing required tables")
        return payload

    def restore_from_bytes(self, raw: bytes) -> None:
        payload = self.parse_dump(raw)
        self._write(payload)


class SyntheticDataVolume:
    """Offline synthetic `/data` directory with fictional credentials & state."""

    def __init__(self, root: Path, *, blank: bool = False) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.credentials_file = self.root / "xiaomi-credentials.json"
        self.state_file = self.root / "state" / "sync-state.json"
        if not blank:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.credentials_file.write_text(
                json.dumps(
                    {
                        "user_id": "synth-user-42",
                        "pass_token": SYNTH_XIAOMI_PASS_TOKEN,
                        "service_token": SYNTH_XIAOMI_SERVICE_TOKEN,
                        "region": "cn",
                    },
                    sort_keys=True,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            self.state_file.write_text(
                json.dumps(
                    {
                        "cursor": "synth-cursor-42",
                        "last_record_id": DEFAULT_RECORD_ID,
                        "last_steps": DEFAULT_RECORD_STEPS,
                    },
                    sort_keys=True,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

    def file_hashes(self) -> dict[str, str]:
        hashes: dict[str, str] = {}
        for path in sorted(self.root.rglob("*")):
            if path.is_file():
                rel = path.relative_to(self.root).as_posix()
                hashes[rel] = _sha256_path(path)
        return hashes

    def corrupt_state_file(self) -> None:
        self.state_file.write_bytes(b"{CORRUPTED_SYNC_STATE_BINARY_\x00\xff")


# ---------------------------------------------------------------------------
# Offline release feed double
# ---------------------------------------------------------------------------


@dataclass
class SyntheticReleaseEntry:
    tag_name: str
    manifest: dict[str, Any] | bytes | None
    draft: bool = False
    prerelease: bool = False
    html_url: str = ""
    published_at: str = "2026-05-31T12:00:00Z"
    include_asset: bool = True
    asset_url_override: str | None = None

    def asset_url(self) -> str:
        if self.asset_url_override is not None:
            return self.asset_url_override
        return (
            f"https://github.com/{OFFICIAL_REPO}/releases/download/"
            f"{self.tag_name}/{OFFICIAL_MANIFEST_NAME}"
        )

    def to_github_release(self) -> dict[str, Any]:
        assets: list[dict[str, Any]] = []
        if self.include_asset:
            assets.append(
                {
                    "name": OFFICIAL_MANIFEST_NAME,
                    "browser_download_url": self.asset_url(),
                }
            )
        return {
            "tag_name": self.tag_name,
            "draft": self.draft,
            "prerelease": self.prerelease,
            "html_url": self.html_url
            or f"https://github.com/{OFFICIAL_REPO}/releases/tag/{self.tag_name}",
            "published_at": self.published_at,
            "assets": assets,
        }


def make_release_entry(
    version: str = DEFAULT_CANDIDATE_VERSION,
    *,
    tag_name: str | None = None,
    image: str = OFFICIAL_IMAGE,
    digest: str | None = DIGEST_B,
    auto_update: bool = True,
    schema_version: int | None = DEFAULT_SCHEMA_VERSION,
    requires_migration: bool | None = False,
    draft: bool = False,
    prerelease: bool = False,
    extra_manifest_fields: Mapping[str, Any] | None = None,
    raw_manifest_bytes: bytes | None = None,
) -> SyntheticReleaseEntry:
    resolved_tag = tag_name if tag_name is not None else f"v{version}"
    if raw_manifest_bytes is not None:
        return SyntheticReleaseEntry(
            tag_name=resolved_tag,
            manifest=raw_manifest_bytes,
            draft=draft,
            prerelease=prerelease,
        )
    manifest: dict[str, Any] = {
        "version": version,
        "image": image,
        "auto_update": auto_update,
    }
    if digest is not None:
        manifest["digest"] = digest
    if schema_version is not None:
        manifest["schema_version"] = schema_version
    if requires_migration is not None:
        manifest["requires_migration"] = requires_migration
    if extra_manifest_fields:
        manifest.update(extra_manifest_fields)
    return SyntheticReleaseEntry(
        tag_name=resolved_tag,
        manifest=manifest,
        draft=draft,
        prerelease=prerelease,
    )


class FakeReleaseSource:
    """Offline GitHub Releases API double supporting `/releases` and `/releases/latest`."""

    def __init__(
        self,
        updater_mod: ModuleType,
        entries: Sequence[SyntheticReleaseEntry],
        *,
        latest_entry: SyntheticReleaseEntry | None = None,
        latest_status_404: bool = False,
        timeout_on_fetch: bool = False,
        events: list[str] | None = None,
    ) -> None:
        self.updater_mod = updater_mod
        self.entries = list(entries)
        self.latest_entry = latest_entry
        self.latest_status_404 = latest_status_404
        self.timeout_on_fetch = timeout_on_fetch
        self.events = events if events is not None else []
        self.requests: list[str] = []

    def http_get(
        self,
        url: str,
        headers: Mapping[str, str],
        max_bytes: int,
        timeout: int = 20,
    ) -> bytes:
        self.requests.append(url)
        self.events.append(f"http_get:{url}")

        if self.timeout_on_fetch:
            raise self.updater_mod.ManifestValidationError(
                "HTTP fetch failed (TimeoutError: version source timed out)"
            )

        parsed = urllib.parse.urlsplit(url)
        path = parsed.path.rstrip("/")

        if path == f"/repos/{OFFICIAL_REPO}/releases":
            payload = [entry.to_github_release() for entry in self.entries]
            return json.dumps(payload).encode("utf-8")

        if path == f"/repos/{OFFICIAL_REPO}/releases/latest":
            if self.latest_status_404 or (
                self.latest_entry is None and not self.entries
            ):
                raise self.updater_mod.HttpStatusError(
                    404, "GitHub HTTP error 404 while fetching release metadata", url=url
                )
            chosen = self.latest_entry if self.latest_entry is not None else self.entries[0]
            return json.dumps(chosen.to_github_release()).encode("utf-8")

        for entry in self.entries:
            if url == entry.asset_url():
                if isinstance(entry.manifest, bytes):
                    return entry.manifest
                if entry.manifest is None:
                    raise self.updater_mod.HttpStatusError(
                        404, "Manifest asset not found", url=url
                    )
                return json.dumps(entry.manifest).encode("utf-8")

        raise self.updater_mod.HttpStatusError(
            404, f"Unexpected URL requested in offline test double: {url}", url=url
        )


# ---------------------------------------------------------------------------
# Offline Docker / Compose / Probe / DB / Backup runtime double
# ---------------------------------------------------------------------------


@dataclass
class FakeImageRecord:
    repo: str
    digest: str
    version: str
    schema_version: int | None = DEFAULT_SCHEMA_VERSION
    image_id: str = ""

    def __post_init__(self) -> None:
        if not self.image_id:
            self.image_id = f"sha256:img-{self.digest.split(':', 1)[-1][:56]}"

    def inspect_dict(self) -> dict[str, Any]:
        labels: dict[str, str] = {"org.opencontainers.image.version": self.version}
        if self.schema_version is not None:
            labels["io.mi-health-link.schema-version"] = str(self.schema_version)
        return {
            "Id": self.image_id,
            "RepoDigests": [f"{self.repo}@{self.digest}"],
            "Config": {"Labels": labels},
        }


@dataclass
class FakeContainer:
    service: str
    container_id: str
    image_ref: str
    image_id: str
    digest: str
    status: str = "running"
    health_status: str = "healthy"
    heartbeat_ts: float | None = None
    recreate_count: int = 0

    def inspect_dict(self) -> dict[str, Any]:
        return {
            "Id": self.container_id,
            "Image": self.image_id,
            "Config": {"Image": self.image_ref},
            "State": {
                "Status": self.status,
                "Health": {"Status": self.health_status},
            },
        }


@dataclass
class FaultPlan:
    fail_schema_read: bool = False
    fail_pull: bool = False
    fail_inspect_target: bool = False
    pull_returns_digest: str | None = None  # e.g. DIGEST_C for I06
    repoint_tag_after_verify: tuple[str, str] | None = None  # (tag, new_digest) for I07
    fail_db_export: bool = False
    zero_byte_db_export: bool = False
    fail_data_backup_enospc: bool = False
    fail_sync_recreate_on_target: bool = False
    mcp_503_on_target: bool = False
    sync_no_heartbeat_on_target: bool = False
    corrupt_and_exit_on_target: bool = False
    exit_on_target: bool = False
    fail_db_restore: bool = False
    old_mcp_503_after_rollback: bool = False


class FakeDockerComposeRuntime:
    """Offline test double for Docker, Docker Compose, psql, pg_dump, pg_restore, /data."""

    def __init__(
        self,
        updater_mod: ModuleType,
        *,
        compose_dir: Path,
        env_file: Path,
        state_dir: Path,
        db: SyntheticDatabase,
        data_vol: SyntheticDataVolume,
        clock: VirtualClock,
        faults: FaultPlan | None = None,
        events: list[str] | None = None,
    ) -> None:
        self.updater_mod = updater_mod
        self.compose_dir = compose_dir
        self.env_file = env_file
        self.state_dir = state_dir
        self.db = db
        self.data_vol = data_vol
        self.clock = clock
        self.faults = faults or FaultPlan()
        self.events = events if events is not None else []

        self.registry_by_digest: dict[str, FakeImageRecord] = {}
        self.registry_tags: dict[str, str] = {}
        self.local_images_by_ref: dict[str, FakeImageRecord] = {}
        self.local_images_by_digest: dict[str, FakeImageRecord] = {}

        self.register_image(
            version=DEFAULT_CURRENT_VERSION,
            digest=DIGEST_A,
            schema_version=DEFAULT_SCHEMA_VERSION,
            preloaded_local=True,
        )
        self.register_image(
            version=DEFAULT_CANDIDATE_VERSION,
            digest=DIGEST_B,
            schema_version=DEFAULT_SCHEMA_VERSION,
            preloaded_local=False,
        )
        self.register_image(
            version=DEFAULT_CANDIDATE_VERSION,
            digest=DIGEST_C,
            schema_version=DEFAULT_SCHEMA_VERSION,
            preloaded_local=False,
            register_tag=False,
        )

        initial_ref = f"{OFFICIAL_IMAGE}:{DEFAULT_CURRENT_VERSION}@{DIGEST_A}"
        initial_img = self.local_images_by_digest[DIGEST_A]

        # Legacy heartbeat file from the old `sync` container (used in R03).
        self.legacy_sync_heartbeat_file = compose_dir / "old_sync_tmp" / "sync-heartbeat"
        self.legacy_sync_heartbeat_file.parent.mkdir(parents=True, exist_ok=True)
        self.legacy_sync_heartbeat_file.write_text(
            f"{self.clock.wall():.3f}\n", encoding="utf-8"
        )

        self._cid_seq = 1
        self.containers: dict[str, FakeContainer] = {
            "mcp": FakeContainer(
                service="mcp",
                container_id="mcp-cid-1",
                image_ref=initial_ref,
                image_id=initial_img.image_id,
                digest=DIGEST_A,
                status="running",
                health_status="healthy",
                heartbeat_ts=self.clock.wall(),
            ),
            "sync": FakeContainer(
                service="sync",
                container_id="sync-cid-1",
                image_ref=initial_ref,
                image_id=initial_img.image_id,
                digest=DIGEST_A,
                status="running",
                health_status="healthy",
                heartbeat_ts=self.clock.wall(),
            ),
            "postgres": FakeContainer(
                service="postgres",
                container_id="postgres-cid-1",
                image_ref="postgres:16-alpine",
                image_id="sha256:pg16-fixed",
                digest="sha256:" + ("9" * 64),
                status="running",
                health_status="healthy",
            ),
            "keycloak-db": FakeContainer(
                service="keycloak-db",
                container_id="keycloak-db-cid-1",
                image_ref="postgres:16-alpine",
                image_id="sha256:pg16-fixed",
                digest="sha256:" + ("9" * 64),
                status="running",
                health_status="healthy",
            ),
            "keycloak": FakeContainer(
                service="keycloak",
                container_id="keycloak-cid-1",
                image_ref="quay.io/keycloak/keycloak:26.1",
                image_id="sha256:kc26-fixed",
                digest="sha256:" + ("8" * 64),
                status="running",
                health_status="healthy",
            ),
        }

        self.commands: list[list[str]] = []
        self.pull_calls: list[str] = []
        self.compose_up_calls: list[list[str]] = []
        self.migration_calls: list[list[str]] = []
        self.backup_db_calls: int = 0
        self.data_backup_attempted: bool = False
        self.db_dumped_ok: bool = False
        self.db_restore_calls: int = 0
        self.data_restore_calls: int = 0
        self.infra_touched: list[str] = []
        self.notifications: list[tuple[str, str]] = []
        self.switch_time_monotonic: float | None = None
        self.rollback_time_monotonic: float | None = None
        self.rolled_back_to_a: bool = False
        self.backup_snapshot_at_first_switch: dict[str, Any] | None = None
        self._repointed_once: bool = False

    def register_image(
        self,
        *,
        version: str,
        digest: str,
        repo: str = OFFICIAL_IMAGE,
        schema_version: int | None = DEFAULT_SCHEMA_VERSION,
        preloaded_local: bool = False,
        register_tag: bool = True,
    ) -> FakeImageRecord:
        rec = FakeImageRecord(
            repo=repo,
            digest=digest,
            version=version,
            schema_version=schema_version,
        )
        self.registry_by_digest[digest] = rec
        if register_tag:
            self.registry_tags[version] = digest
            self.registry_tags[f"v{version}"] = digest
        if preloaded_local:
            self.local_images_by_digest[digest] = rec
            self.local_images_by_ref[f"{repo}:{version}@{digest}"] = rec
            self.local_images_by_ref[f"{repo}@{digest}"] = rec
            self.local_images_by_ref[f"{repo}:{version}"] = rec
        return rec

    def _next_cid(self, service: str) -> str:
        self._cid_seq += 1
        return f"{service}-cid-{self._cid_seq}"

    def _parse_ref(self, ref: str) -> tuple[str, str, str | None]:
        digest: str | None = None
        head = ref.strip()
        if "@" in head:
            head, digest = head.split("@", 1)
        if ":" in head.rsplit("/", 1)[-1]:
            repo, tag = head.rsplit(":", 1)
        else:
            repo, tag = head, ""
        return repo, tag, digest

    def _resolve_image_for_compose(self, ref: str) -> FakeImageRecord | None:
        repo, tag, digest = self._parse_ref(ref)
        if digest is not None:
            return self.local_images_by_digest.get(digest) or self.registry_by_digest.get(
                digest
            )
        resolved_digest = self.registry_tags.get(tag)
        if resolved_digest is None:
            return None
        return self.registry_by_digest.get(resolved_digest)

    def _inspect_backups_on_disk(self) -> dict[str, Any]:
        backups_root = self.state_dir / "backups"
        if not backups_root.is_dir():
            return {"dirs": [], "has_db_dump": False, "has_data_backup": False}
        dirs = sorted(p for p in backups_root.iterdir() if p.is_dir())
        has_db_dump = False
        has_data_backup = False
        for d in dirs:
            if (d / "db.dump").is_file() and (d / "db.dump").stat().st_size > 0:
                has_db_dump = True
            for child in d.rglob("*"):
                if not child.is_file():
                    continue
                rel = child.relative_to(d).as_posix().lower()
                if (
                    "xiaomi-credentials.json" in rel
                    or "sync-state.json" in rel
                    or ("data" in rel and child.stat().st_size > 0)
                ):
                    has_data_backup = True
        return {
            "dirs": [str(d) for d in dirs],
            "has_db_dump": has_db_dump,
            "has_data_backup": has_data_backup,
        }

    def which(self, name: str) -> str | None:
        if name in {"pg_dump", "pg_restore", "psql", "docker", "tar"}:
            return f"/fake/bin/{name}"
        return None

    def send_ntfy(
        self, url: str, token: str | None, title: str, message: str
    ) -> None:
        self.notifications.append((title, message))
        self.events.append(f"notify:{title}")

    def http_health_check(self, port: int, timeout: float = 3.0) -> tuple[bool, str]:
        mcp = self.containers["mcp"]
        if mcp.status != "running":
            return False, f"mcp container not running ({mcp.status})"
        if mcp.digest != DIGEST_A and self.faults.mcp_503_on_target:
            return False, "unexpected health response (status=503)"
        if self.rolled_back_to_a and mcp.digest == DIGEST_A and self.faults.old_mcp_503_after_rollback:
            return False, "unexpected health response (status=503)"
        if mcp.health_status != "healthy":
            return False, f"mcp health is {mcp.health_status}"
        sync = self.containers["sync"]
        if (
            mcp.digest != DIGEST_A
            and sync.digest == mcp.digest
            and sync.status == "running"
            and sync.health_status == "healthy"
            and sync.heartbeat_ts is not None
        ):
            if "dual_health_pass" not in self.events:
                self.events.append("dual_health_pass")
        return True, "ok"

    def run_cmd(
        self,
        cmd: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        input_bytes: bytes | None = None,
        stdout_path: Path | None = None,
        timeout: int = 300,
    ) -> Any:
        CR = self.updater_mod.CommandResult
        argv = [str(part) for part in cmd]
        self.commands.append(argv)

        # Detect any migration or DB-init invocations.
        joined = " ".join(argv)
        if any(tok in argv for tok in ("init-db", "migrate-postgres")) or (
            "ALTER TABLE" in joined.upper() and "DROP COLUMN" in joined.upper()
        ):
            self.migration_calls.append(argv)
            self.events.append("migration_invoked")

        # 1. Host pg_restore
        if argv and Path(argv[0]).name == "pg_restore":
            return self._handle_pg_restore(argv, input_bytes=input_bytes, env=env)

        # 2. Host pg_dump
        if argv and Path(argv[0]).name == "pg_dump":
            out_path = stdout_path
            if "-f" in argv:
                idx = argv.index("-f")
                if idx + 1 < len(argv):
                    out_path = Path(argv[idx + 1])
            return self._handle_pg_dump(out_path)

        # 3. Host psql
        if argv and Path(argv[0]).name == "psql":
            sql = argv[argv.index("-c") + 1] if "-c" in argv else ""
            return self._handle_psql(sql)

        # 4. Host tar (if used for /data backup/restore)
        if argv and Path(argv[0]).name == "tar":
            return self._handle_data_archive_cmd(argv)

        # 5. Docker CLI commands
        if argv and Path(argv[0]).name == "docker":
            if len(argv) >= 2 and argv[1] == "compose":
                return self._handle_compose(
                    argv, env=env, input_bytes=input_bytes, stdout_path=stdout_path
                )
            if len(argv) >= 3 and argv[1] == "pull":
                return self._handle_docker_pull(argv[2])
            if len(argv) >= 4 and argv[1] == "image" and argv[2] == "inspect":
                return self._handle_docker_image_inspect(argv[3])
            if len(argv) >= 3 and argv[1] == "inspect":
                return self._handle_docker_container_inspect(argv[2])
            if len(argv) >= 2 and argv[1] in {"run", "cp"}:
                if "/data" in joined or "mi_health_data" in joined:
                    return self._handle_data_archive_cmd(argv)

        return CR(returncode=1, stdout="", stderr=f"unsupported fake command: {argv}")

    def _handle_docker_pull(self, ref: str) -> Any:
        CR = self.updater_mod.CommandResult
        self.pull_calls.append(ref)
        self.events.append(f"docker_pull:{ref}")
        if self.faults.fail_pull:
            return CR(
                returncode=1,
                stdout="",
                stderr=f"Error response from daemon: pull access denied for {ref}",
            )
        repo, tag, digest = self._parse_ref(ref)
        actual_digest = self.faults.pull_returns_digest or digest
        if actual_digest is None:
            actual_digest = self.registry_tags.get(tag)
        if actual_digest is None or actual_digest not in self.registry_by_digest:
            return CR(
                returncode=1,
                stdout="",
                stderr=f"manifest unknown for {ref}",
            )
        rec = self.registry_by_digest[actual_digest]
        if self.faults.pull_returns_digest:
            # Simulates mismatch where pulled ref actually resolves to a different digest.
            pulled_rec = FakeImageRecord(
                repo=rec.repo,
                digest=self.faults.pull_returns_digest,
                version=rec.version,
                schema_version=rec.schema_version,
            )
            self.local_images_by_ref[ref] = pulled_rec
            self.local_images_by_digest[self.faults.pull_returns_digest] = pulled_rec
        else:
            self.local_images_by_ref[ref] = rec
            self.local_images_by_digest[rec.digest] = rec
        return CR(returncode=0, stdout=f"Digest: {actual_digest}\n", stderr="")

    def _handle_docker_image_inspect(self, ref: str) -> Any:
        CR = self.updater_mod.CommandResult
        is_installed_a = DIGEST_A in ref
        if not is_installed_a and self.faults.fail_inspect_target:
            self.events.append(f"docker_image_inspect_failed:{ref}")
            return CR(returncode=1, stdout="", stderr=f"Error: No such image: {ref}")

        rec = self.local_images_by_ref.get(ref)
        if rec is None:
            _, _, digest = self._parse_ref(ref)
            if digest is not None:
                rec = self.local_images_by_digest.get(digest)
        if rec is None:
            return CR(returncode=1, stdout="", stderr=f"Error: No such image: {ref}")

        if not is_installed_a:
            self.events.append(f"verify_image:{rec.digest}")
            if rec.digest == DIGEST_B:
                self.events.append("verify_image_B")
            if (
                self.faults.repoint_tag_after_verify is not None
                and not self._repointed_once
            ):
                tag_name, new_digest = self.faults.repoint_tag_after_verify
                self.registry_tags[tag_name] = new_digest
                self.registry_tags[f"v{tag_name}"] = new_digest
                self.registry_tags["latest"] = new_digest
                self._repointed_once = True
                self.events.append(f"tag_repointed:{tag_name}->{new_digest}")

        return CR(returncode=0, stdout=json.dumps([rec.inspect_dict()]), stderr="")

    def _handle_docker_container_inspect(self, cid: str) -> Any:
        CR = self.updater_mod.CommandResult
        for container in self.containers.values():
            if container.container_id == cid:
                return CR(
                    returncode=0,
                    stdout=json.dumps([container.inspect_dict()]),
                    stderr="",
                )
        return CR(returncode=1, stdout="", stderr=f"Error: No such object: {cid}")

    def _compose_subcommand(self, argv: list[str]) -> list[str]:
        idx = 2
        while idx < len(argv):
            if argv[idx] in {"-f", "--file", "--env-file", "-p", "--project-name"}:
                idx += 2
            else:
                break
        return argv[idx:]

    def _handle_compose(
        self,
        argv: list[str],
        *,
        env: Mapping[str, str] | None,
        input_bytes: bytes | None,
        stdout_path: Path | None,
    ) -> Any:
        CR = self.updater_mod.CommandResult
        sub = self._compose_subcommand(argv)
        if not sub:
            return CR(returncode=1, stdout="", stderr="empty compose subcommand")

        if sub[0] == "ps":
            svc = sub[-1]
            c = self.containers.get(svc)
            return CR(returncode=0, stdout=f"{c.container_id}\n" if c else "", stderr="")

        if sub[0] == "exec":
            joined = " ".join(sub)
            if "pg_dump" in joined:
                return self._handle_pg_dump(stdout_path)
            if "pg_restore" in joined:
                return self._handle_pg_restore(sub, input_bytes=input_bytes, env=env)
            if "psql" in joined:
                sql = sub[-1] if "--" in sub else ""
                return self._handle_psql(sql)
            return CR(returncode=1, stdout="", stderr=f"unsupported compose exec: {sub}")

        if sub[0] == "up":
            return self._handle_compose_up(sub)

        if sub[0] in {"restart", "stop", "rm"}:
            for infra in PROTECTED_INFRA_SERVICES:
                if infra in sub:
                    self.infra_touched.append(f"{sub[0]}:{infra}")
            return CR(returncode=0, stdout="", stderr="")

        if sub[0] == "run":
            joined = " ".join(sub)
            if "/data" in joined or "tar" in joined:
                return self._handle_data_archive_cmd(sub)
            return CR(returncode=0, stdout="", stderr="")

        return CR(returncode=1, stdout="", stderr=f"unsupported compose cmd: {sub}")

    def _handle_psql(self, sql: str) -> Any:
        CR = self.updater_mod.CommandResult
        if self.faults.fail_schema_read:
            self.events.append("schema_read_failed")
            return CR(
                returncode=1,
                stdout="",
                stderr="psql: error: connection to server failed",
            )
        normalized = " ".join(sql.split())
        if "to_regclass('public.mi_health_schema_meta')" in normalized:
            return CR(returncode=0, stdout="meta\n", stderr="")
        if "FROM public.mi_health_schema_meta" in normalized:
            return CR(returncode=0, stdout=f"{self.db.schema_version}\n", stderr="")
        if "SELECT steps FROM public.health_records" in normalized:
            rec = self.db.get_record(DEFAULT_RECORD_ID)
            return CR(
                returncode=0,
                stdout=f"{rec['steps']}\n" if rec else "",
                stderr="",
            )
        return CR(returncode=1, stdout="", stderr=f"unhandled psql query: {sql}")

    def _handle_pg_dump(self, out_path: Path | None) -> Any:
        CR = self.updater_mod.CommandResult
        self.backup_db_calls += 1
        self.events.append("db_backup_start")
        if out_path is None:
            return CR(returncode=1, stdout="", stderr="pg_dump missing output path")

        if self.faults.fail_db_export:
            out_path.write_bytes(b"PGDMP_PARTIAL_CORRUPT")
            self.events.append("db_backup_failed")
            return CR(
                returncode=1,
                stdout="",
                stderr="pg_dump: error: connection to database lost mid-export",
            )

        if self.faults.zero_byte_db_export:
            out_path.write_bytes(b"")
            self.events.append("db_backup_zero_bytes")
            return CR(returncode=0, stdout="", stderr="")

        out_path.write_bytes(self.db.dump_bytes())
        self.db_dumped_ok = True
        self.events.append("db_backup_dumped")
        return CR(returncode=0, stdout="", stderr="")

    def _handle_pg_restore(
        self,
        argv: Sequence[str],
        *,
        input_bytes: bytes | None,
        env: Mapping[str, str] | None,
    ) -> Any:
        CR = self.updater_mod.CommandResult
        if "--list" in argv or "-l" in argv:
            raw = input_bytes
            if raw is None:
                # Last non-flag argument is dump path.
                candidates = [a for a in argv[1:] if not a.startswith("-")]
                if candidates:
                    p = Path(candidates[-1])
                    raw = p.read_bytes() if p.is_file() else b""
            try:
                SyntheticDatabase.parse_dump(raw or b"")
            except Exception as exc:
                self.events.append("db_backup_verify_failed")
                return CR(
                    returncode=1,
                    stdout="",
                    stderr=f"pg_restore: error: invalid archive ({exc})",
                )
            self.events.append("db_backup_verified")
            toc = (
                "; Archive created by synthetic pg_dump\n"
                "1; 1259 16384 TABLE public health_records postgres\n"
                "2; 1259 16385 TABLE public mi_health_schema_meta postgres\n"
                "3; 0 16384 TABLE DATA public health_records postgres\n"
            )
            return CR(returncode=0, stdout=toc, stderr="")

        # Actual DB restore path.
        self.db_restore_calls += 1
        self.events.append("db_restore_attempt")
        if self.faults.fail_db_restore:
            self.events.append("db_restore_failed")
            return CR(
                returncode=1,
                stdout="",
                stderr="pg_restore: error: failed to restore database archive",
            )
        raw = input_bytes
        if raw is None:
            candidates = [a for a in argv[1:] if not a.startswith("-")]
            if candidates:
                p = Path(candidates[-1])
                raw = p.read_bytes() if p.is_file() else b""
        try:
            self.db.restore_from_bytes(raw or b"")
        except Exception as exc:
            return CR(returncode=1, stdout="", stderr=f"pg_restore failed: {exc}")
        self.events.append("db_restore_succeeded")
        return CR(returncode=0, stdout="", stderr="")

    def _handle_data_archive_cmd(self, argv: Sequence[str]) -> Any:
        CR = self.updater_mod.CommandResult
        joined = " ".join(argv)
        is_extract = "-x" in argv or "--extract" in argv or "restore" in joined
        if not is_extract:
            self.data_backup_attempted = True
            self.events.append("data_backup_attempt")
            if self.faults.fail_data_backup_enospc:
                self.events.append("data_backup_enospc")
                return CR(
                    returncode=1,
                    stdout="",
                    stderr="tar: write error: No space left on device",
                )
            # Write a real tar archive of synthetic /data to the target archive path if given.
            archive_path = self._extract_flag_value(argv, ("-f", "--file"))
            if archive_path:
                with tarfile.open(archive_path, "w") as tf:
                    for item in sorted(self.data_vol.root.rglob("*")):
                        if item.is_file():
                            tf.add(item, arcname=item.relative_to(self.data_vol.root).as_posix())
            self.events.append("data_backup_complete")
            return CR(returncode=0, stdout="", stderr="")

        self.data_restore_calls += 1
        self.events.append("data_restore_attempt")
        archive_path = self._extract_flag_value(argv, ("-f", "--file"))
        target_dir = self._extract_flag_value(argv, ("-C", "--directory"))
        dest = Path(target_dir) if target_dir else self.data_vol.root
        if archive_path and Path(archive_path).is_file():
            dest.mkdir(parents=True, exist_ok=True)
            with tarfile.open(archive_path, "r") as tf:
                tf.extractall(dest)
        self.events.append("data_restore_succeeded")
        return CR(returncode=0, stdout="", stderr="")

    @staticmethod
    def _extract_flag_value(argv: Sequence[str], flags: Sequence[str]) -> str | None:
        for flag in flags:
            if flag in argv:
                idx = argv.index(flag)
                if idx + 1 < len(argv):
                    return argv[idx + 1]
        return None

    def _handle_compose_up(self, sub: list[str]) -> Any:
        CR = self.updater_mod.CommandResult
        self.compose_up_calls.append(list(sub))

        services: list[str] = []
        skip_next = False
        for token in sub[1:]:
            if skip_next:
                skip_next = False
                continue
            if token in {"--pull", "--scale", "--timeout", "-t"}:
                skip_next = True
                continue
            if token.startswith("-"):
                continue
            services.append(token)

        for infra in PROTECTED_INFRA_SERVICES:
            if infra in services:
                self.infra_touched.append(f"up:{infra}")

        env_vals = self.updater_mod.parse_env_file(self.env_file)
        desired_ref = env_vals.get("MI_HEALTH_IMAGE", "").strip()
        resolved_img = self._resolve_image_for_compose(desired_ref)
        if resolved_img is None:
            return CR(
                returncode=1,
                stdout="",
                stderr=f"compose up failed: image {desired_ref!r} not found",
            )

        is_switching_to_target = resolved_img.digest != DIGEST_A
        if is_switching_to_target:
            if self.backup_snapshot_at_first_switch is None:
                self.backup_snapshot_at_first_switch = self._inspect_backups_on_disk()
            self.switch_time_monotonic = self.clock.monotonic()
            self.events.append(f"switch_services:{resolved_img.digest}")
        else:
            self.rollback_time_monotonic = self.clock.monotonic()
            self.rolled_back_to_a = True
            self.events.append("rollback_services:A")

        for svc in services:
            if svc not in {"mcp", "sync"}:
                continue

            if (
                is_switching_to_target
                and svc == "sync"
                and self.faults.fail_sync_recreate_on_target
            ):
                # Partial cutover: mcp already switched to B, sync recreate fails!
                self.containers["sync"] = FakeContainer(
                    service="sync",
                    container_id=self._next_cid("sync"),
                    image_ref=desired_ref,
                    image_id=resolved_img.image_id,
                    digest=resolved_img.digest,
                    status="exited",
                    health_status="unhealthy",
                    heartbeat_ts=None,
                    recreate_count=self.containers["sync"].recreate_count + 1,
                )
                self.events.append("sync_recreate_failed")
                return CR(
                    returncode=1,
                    stdout="",
                    stderr="Error recreating service sync: container start failed",
                )

            status = "running"
            health_status = "healthy"
            heartbeat_ts: float | None = self.clock.wall()

            if is_switching_to_target:
                if svc == "mcp" and self.faults.mcp_503_on_target:
                    health_status = "starting"
                if svc == "sync" and self.faults.sync_no_heartbeat_on_target:
                    health_status = "starting"
                    heartbeat_ts = None
                if svc == "mcp" and (
                    self.faults.corrupt_and_exit_on_target or self.faults.exit_on_target
                ):
                    status = "exited"
                    health_status = "unhealthy"
            else:
                if svc == "mcp" and self.faults.old_mcp_503_after_rollback:
                    health_status = "starting"

            self.containers[svc] = FakeContainer(
                service=svc,
                container_id=self._next_cid(svc),
                image_ref=desired_ref,
                image_id=resolved_img.image_id,
                digest=resolved_img.digest,
                status=status,
                health_status=health_status,
                heartbeat_ts=heartbeat_ts,
                recreate_count=self.containers[svc].recreate_count + 1,
            )

        if is_switching_to_target and self.faults.corrupt_and_exit_on_target:
            # Post-cutover fault (R04): DB steps corrupted to 0, /data state corrupted, service exits.
            self.db.set_steps(0, DEFAULT_RECORD_ID)
            self.data_vol.corrupt_state_file()
            self.events.append("post_switch_corruption_and_exit")

        return CR(returncode=0, stdout="", stderr="")


# ---------------------------------------------------------------------------
# Thin adapter harness wrapping the real deploy/mi-health-link-update.py
# ---------------------------------------------------------------------------


def _combined_text(
    status: Mapping[str, Any] | None,
    state_dir: Path,
    notifications: Sequence[tuple[str, str]],
    extra: str = "",
) -> str:
    parts: list[str] = []
    if status is not None:
        parts.append(json.dumps(status, ensure_ascii=False, sort_keys=True))
    for fname in ("status.json", "update.log", "state.json"):
        p = state_dir / fname
        if p.is_file():
            parts.append(p.read_text(encoding="utf-8", errors="replace"))
    for title, msg in notifications:
        parts.append(f"{title}\n{msg}")
    if extra:
        parts.append(extra)
    return "\n".join(parts)


class _EnospcDataBackupGuard:
    """Injects ENOSPC when Python code attempts to write a `/data` backup artifact."""

    def __init__(self, backups_root: Path, runtime: FakeDockerComposeRuntime) -> None:
        self.backups_root = backups_root.resolve()
        self.runtime = runtime
        self._orig_os_open: Any = None
        self._orig_path_open: Any = None
        self._orig_open: Any = None

    def _is_data_backup_target(self, target: Any) -> bool:
        try:
            p = Path(os.fspath(target)).resolve()
        except Exception:
            return False
        try:
            rel = p.relative_to(self.backups_root).as_posix().lower()
        except ValueError:
            return False
        # Only trigger on /data backup files, never on .env, docker-compose.yml, db.dump, state.json, manifest.
        return any(
            token in rel
            for token in ("data", "xiaomi-credentials", "sync-state")
        )

    def __enter__(self) -> "_EnospcDataBackupGuard":
        import builtins

        self._orig_os_open = os.open
        self._orig_open = builtins.open

        def wrapped_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
            if writing and self._is_data_backup_target(path):
                self.runtime.data_backup_attempted = True
                self.runtime.events.append("data_backup_enospc")
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))
            return self._orig_os_open(path, flags, *args, **kwargs)

        def wrapped_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if any(m in mode for m in ("w", "a", "x", "+")) and self._is_data_backup_target(file):
                self.runtime.data_backup_attempted = True
                self.runtime.events.append("data_backup_enospc")
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(file))
            return self._orig_open(file, mode, *args, **kwargs)

        os.open = wrapped_os_open  # type: ignore[assignment]
        builtins.open = wrapped_open  # type: ignore[assignment]
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        import builtins

        if self._orig_os_open is not None:
            os.open = self._orig_os_open  # type: ignore[assignment]
        if self._orig_open is not None:
            builtins.open = self._orig_open  # type: ignore[assignment]


class UpdaterAcceptanceHarness:
    """Thin isolated adapter around the real `deploy/mi-health-link-update.py`."""

    def __init__(
        self,
        tmp_path: Path,
        *,
        mode: str | None = "auto",
        releases: Sequence[SyntheticReleaseEntry] | None = None,
        latest_entry: SyntheticReleaseEntry | None = None,
        latest_status_404: bool = False,
        timeout_on_fetch: bool = False,
        faults: FaultPlan | None = None,
        health_timeout_seconds: int = 15,
        extra_env: Mapping[str, str] | None = None,
        extra_images: Sequence[dict[str, Any]] = (),
    ) -> None:
        self.mod = _load_updater_module()
        self.tmp_path = tmp_path
        self.compose_dir = tmp_path / "stack"
        self.compose_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir = self.compose_dir / ".updater-state"
        self.compose_file = self.compose_dir / "docker-compose.yml"
        self.env_file = self.compose_dir / ".env"

        self.clock = VirtualClock()
        self.events: list[str] = []
        self.db = SyntheticDatabase(tmp_path / "fake_pg" / "db.json")
        self.data_vol = SyntheticDataVolume(tmp_path / "data")

        self.compose_file.write_text(
            (
                "services:\n"
                "  postgres:\n"
                "    image: postgres:16-alpine\n"
                "  mcp:\n"
                f"    image: ${{MI_HEALTH_IMAGE:-{OFFICIAL_IMAGE}:{DEFAULT_CURRENT_VERSION}@{DIGEST_A}}}\n"
                "    volumes:\n"
                "      - ${MI_HEALTH_DATA_DIR:-./data}:/data\n"
                "  sync:\n"
                f"    image: ${{MI_HEALTH_IMAGE:-{OFFICIAL_IMAGE}:{DEFAULT_CURRENT_VERSION}@{DIGEST_A}}}\n"
                "    volumes:\n"
                "      - ${MI_HEALTH_DATA_DIR:-./data}:/data\n"
                "  keycloak-db:\n"
                "    image: postgres:16-alpine\n"
                "  keycloak:\n"
                "    image: quay.io/keycloak/keycloak:26.1\n"
            ),
            encoding="utf-8",
        )

        env_lines = [
            f"MI_HEALTH_IMAGE={OFFICIAL_IMAGE}:{DEFAULT_CURRENT_VERSION}@{DIGEST_A}",
            "MI_HEALTH_DB_MODE=compose",
            f"MI_HEALTH_SCHEMA_VERSION={DEFAULT_SCHEMA_VERSION}",
            f"MI_HEALTH_DATA_DIR={self.data_vol.root}",
            f"MI_HEALTH_UPDATE_HEALTH_TIMEOUT_SECONDS={health_timeout_seconds}",
            "MI_HEALTH_UPDATE_NTFY_URL=https://ntfy.example.invalid/mi-health-link-updates",
            f"MI_HEALTH_UPDATE_NTFY_TOKEN={SYNTH_NTFY_TOKEN}",
            "POSTGRES_DB=mi_health_link",
            "POSTGRES_ADMIN_USER=postgres",
            f"POSTGRES_ADMIN_PASSWORD={SYNTH_PG_ADMIN_PASSWORD}",
            "POSTGRES_APP_USER=mi_health_app",
            f"POSTGRES_APP_PASSWORD={SYNTH_PG_APP_PASSWORD}",
            f"XIAOMI_PASS_TOKEN={SYNTH_XIAOMI_PASS_TOKEN}",
            "XIAOMI_CREDENTIALS_FILE=/data/xiaomi-credentials.json",
            "MCP_PORT=8765",
        ]
        if mode is not None:
            env_lines.insert(1, f"MI_HEALTH_UPDATE_MODE={mode}")
        if extra_env:
            for k, v in extra_env.items():
                env_lines.append(f"{k}={v}")
        self.env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")

        if releases is None:
            releases = [make_release_entry()]
        self.release_source = FakeReleaseSource(
            self.mod,
            releases,
            latest_entry=latest_entry,
            latest_status_404=latest_status_404,
            timeout_on_fetch=timeout_on_fetch,
            events=self.events,
        )
        self.faults = faults or FaultPlan()
        self.runtime = FakeDockerComposeRuntime(
            self.mod,
            compose_dir=self.compose_dir,
            env_file=self.env_file,
            state_dir=self.state_dir,
            db=self.db,
            data_vol=self.data_vol,
            clock=self.clock,
            faults=self.faults,
            events=self.events,
        )
        for img_spec in extra_images:
            self.runtime.register_image(**img_spec)

        # Record initial baselines for invariance checks.
        self.initial_env_text = self.env_file.read_text(encoding="utf-8")
        self.initial_env_sha256 = _sha256_path(self.env_file)
        self.initial_compose_sha256 = _sha256_path(self.compose_file)
        self.initial_db_hash = self.db.snapshot_hash()
        self.initial_data_hashes = self.data_vol.file_hashes()
        self.initial_mcp_cid = self.runtime.containers["mcp"].container_id
        self.initial_sync_cid = self.runtime.containers["sync"].container_id
        self.health_timeout_seconds = health_timeout_seconds

    def build_updater(self, *, mode_override: str | None = None) -> Any:
        config = self.mod.load_updater_config(
            self.compose_dir,
            env_file=self.env_file,
            compose_file=self.compose_file,
            state_dir=self.state_dir,
            mode_override=mode_override,
        )
        return self.mod.ComposeUpdater(
            config,
            run_cmd=self.runtime.run_cmd,
            http_get=self.release_source.http_get,
            http_health_check=self.runtime.http_health_check,
            send_ntfy=self.runtime.send_ntfy,
            which=self.runtime.which,
            sleep_fn=self.clock.sleep,
            clock_fn=self.clock.monotonic,
            wall_clock_fn=self.clock.wall,
        )

    def _invoke(self, fn: Callable[[], tuple[int, dict[str, Any]]]) -> tuple[int, dict[str, Any]]:
        if self.faults.fail_data_backup_enospc:
            with _EnospcDataBackupGuard(self.state_dir / "backups", self.runtime):
                return fn()
        return fn()

    def run_scheduled(self) -> tuple[int, dict[str, Any]]:
        updater = self.build_updater()
        return self._invoke(lambda: updater.run(action="run", scheduled=True))

    def run_check(self) -> tuple[int, dict[str, Any]]:
        updater = self.build_updater()
        return self._invoke(lambda: updater.run(action="check"))

    def run_apply(
        self,
        *,
        target_version: str | None = None,
        allow_non_patch: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        updater = self.build_updater()
        sig = inspect.signature(updater.run)
        kwargs: dict[str, Any] = {
            "action": "apply",
            "allow_non_patch": allow_non_patch,
        }
        if target_version is not None:
            if "target_version" in sig.parameters:
                kwargs["target_version"] = target_version
            elif "version" in sig.parameters:
                kwargs["version"] = target_version
            elif len(self.release_source.entries) > 1:
                pytest.fail(
                    "Real updater ComposeUpdater.run() does not accept a target version "
                    f"parameter to explicitly apply {target_version!r} from multiple releases"
                )
        return self._invoke(lambda: updater.run(**kwargs))

    def restore_backup_to(
        self,
        backup_dir: Path,
        *,
        target_compose_dir: Path,
        target_data_dir: Path,
        target_db: SyntheticDatabase,
    ) -> Any:
        """Call the real updater's backup restore entrypoint (must exist, never faked)."""
        updater = self.build_updater()
        restore_fn = getattr(updater, "restore_backup", None) or getattr(
            self.mod, "restore_backup", None
        )
        if restore_fn is None:
            parser = self.mod.build_arg_parser()
            subcommands: set[str] = set()
            for action in parser._actions:
                if hasattr(action, "choices") and isinstance(action.choices, Mapping):
                    subcommands.update(str(k) for k in action.choices.keys())
            if "restore" not in subcommands:
                pytest.fail(
                    "Real updater deploy/mi-health-link-update.py lacks a backup restore "
                    "entrypoint (no restore_backup() method and no 'restore' CLI subcommand)"
                )
            pytest.fail(
                "Real updater exposes a 'restore' CLI subcommand; wire thin adapter invocation"
            )

        target_runtime = FakeDockerComposeRuntime(
            self.mod,
            compose_dir=target_compose_dir,
            env_file=target_compose_dir / ".env",
            state_dir=self.state_dir,
            db=target_db,
            data_vol=SyntheticDataVolume(target_data_dir, blank=True),
            clock=self.clock,
        )
        sig = inspect.signature(restore_fn)
        call_kwargs: dict[str, Any] = {}
        for name in sig.parameters:
            if name in {"backup_dir", "backup_path"}:
                call_kwargs[name] = backup_dir
            elif name in {"target_compose_dir", "compose_dir", "target_dir"}:
                call_kwargs[name] = target_compose_dir
            elif name in {"target_data_dir", "data_dir"}:
                call_kwargs[name] = target_data_dir
            elif name == "run_cmd":
                call_kwargs[name] = target_runtime.run_cmd
            elif name == "which":
                call_kwargs[name] = target_runtime.which
        return restore_fn(**call_kwargs)

    # --- Reusable spec invariant assertions ---

    def persisted_image(self) -> str:
        return self.mod.parse_env_file(self.env_file).get("MI_HEALTH_IMAGE", "").strip()

    def combined_output(
        self, status: Mapping[str, Any] | None = None, extra: str = ""
    ) -> str:
        return _combined_text(status, self.state_dir, self.runtime.notifications, extra)

    def assert_no_secrets_leaked(
        self, status: Mapping[str, Any] | None = None, extra: str = ""
    ) -> None:
        text = self.combined_output(status, extra)
        for secret in ALL_SYNTH_SECRETS:
            assert secret not in text, (
                f"Synthetic secret leaked in updater output/logs/status: {secret[:12]}..."
            )

    def assert_infra_untouched(self) -> None:
        assert not self.runtime.infra_touched, (
            f"Protected infra services must never be touched: {self.runtime.infra_touched}"
        )
        assert self.runtime.containers["postgres"].container_id == "postgres-cid-1"
        assert self.runtime.containers["keycloak-db"].container_id == "keycloak-db-cid-1"
        assert self.runtime.containers["keycloak"].container_id == "keycloak-cid-1"

    def assert_unchanged(
        self,
        status: Mapping[str, Any] | None = None,
        extra: str = "",
    ) -> None:
        """Spec '保持原状': both services healthy on A, DB/data/env unchanged, no migration/recreate/restart."""
        mcp = self.runtime.containers["mcp"]
        sync = self.runtime.containers["sync"]
        assert mcp.status == "running" and mcp.health_status == "healthy"
        assert sync.status == "running" and sync.health_status == "healthy"
        assert mcp.digest == DIGEST_A, f"expected mcp on digest A, got {mcp.digest}"
        assert sync.digest == DIGEST_A, f"expected sync on digest A, got {sync.digest}"
        assert mcp.container_id == self.initial_mcp_cid, "mcp must not be recreated/restarted"
        assert sync.container_id == self.initial_sync_cid, "sync must not be recreated/restarted"
        assert self.runtime.compose_up_calls == [], (
            f"unexpected service switch/recreate calls: {self.runtime.compose_up_calls}"
        )
        assert self.runtime.migration_calls == [], (
            f"unexpected migration calls: {self.runtime.migration_calls}"
        )
        assert self.db.snapshot_hash() == self.initial_db_hash
        assert self.db.get_record(DEFAULT_RECORD_ID)["steps"] == DEFAULT_RECORD_STEPS
        assert self.db.schema_version == DEFAULT_SCHEMA_VERSION
        assert self.data_vol.file_hashes() == self.initial_data_hashes
        assert self.persisted_image() == f"{OFFICIAL_IMAGE}:{DEFAULT_CURRENT_VERSION}@{DIGEST_A}"
        assert _sha256_path(self.env_file) == self.initial_env_sha256
        self.assert_infra_untouched()
        self.assert_no_secrets_leaked(status, extra)

    def assert_check_only(
        self,
        status: Mapping[str, Any] | None = None,
        extra: str = "",
    ) -> None:
        """Spec '仅检查': unchanged PLUS zero image pulls and zero backups."""
        self.assert_unchanged(status, extra)
        assert self.runtime.pull_calls == [], (
            f"check-only must not pull images, got: {self.runtime.pull_calls}"
        )
        assert self.runtime.backup_db_calls == 0, "check-only must not run DB backups"
        assert not self.runtime.data_backup_attempted, "check-only must not run /data backups"
        backups_root = self.state_dir / "backups"
        backup_dirs = list(backups_root.iterdir()) if backups_root.is_dir() else []
        assert backup_dirs == [], f"check-only must not create backup dirs: {backup_dirs}"

    def assert_not_reported_success(self, rc: int, status: Mapping[str, Any]) -> None:
        assert status.get("outcome") != "updated", (
            f"Failure case must never report upgrade success: {status}"
        )

    def assert_backup_contains_db_and_data(self, backup_dir: Path) -> None:
        assert backup_dir.is_dir(), f"Missing backup directory: {backup_dir}"
        db_dump = backup_dir / "db.dump"
        assert db_dump.is_file() and db_dump.stat().st_size > 0, (
            f"Backup missing verified non-empty db.dump: {backup_dir}"
        )
        SyntheticDatabase.parse_dump(db_dump.read_bytes())

        # Check `/data` was backed up (either copied files or a tar/zip archive containing them).
        found_data = False
        for child in backup_dir.rglob("*"):
            if not child.is_file():
                continue
            rel = child.relative_to(backup_dir).as_posix().lower()
            if "xiaomi-credentials.json" in rel or "sync-state.json" in rel:
                found_data = True
                break
            if child.suffix in {".tar", ".gz", ".tgz"} or ".tar." in child.name:
                try:
                    with tarfile.open(child, "r:*") as tf:
                        names = tf.getnames()
                        if any("xiaomi-credentials.json" in n for n in names) and any(
                            "sync-state.json" in n for n in names
                        ):
                            found_data = True
                            break
                except tarfile.TarError:
                    pass
        assert found_data, (
            f"Backup at {backup_dir} does not contain `/data` credentials and state files "
            f"(files present: {[p.relative_to(backup_dir).as_posix() for p in backup_dir.rglob('*') if p.is_file()]})"
        )

    def assert_rollback_succeeded(self, rc: int, status: Mapping[str, Any]) -> None:
        """Spec '回滚成功': upgrade failed, recovery explicitly reported, services healthy on A, DB/data/ref restored, backup preserved."""
        assert rc != 0, f"Rolled-back upgrade must still fail (rc!=0), got rc={rc}"
        self.assert_not_reported_success(rc, status)
        assert status.get("outcome") == "rolled_back" or status.get("rollback_succeeded") is True, (
            f"Rollback must explicitly report recovery succeeded: {status}"
        )
        mcp = self.runtime.containers["mcp"]
        sync = self.runtime.containers["sync"]
        assert mcp.status == "running" and mcp.health_status == "healthy"
        assert sync.status == "running" and sync.health_status == "healthy"
        assert mcp.digest == DIGEST_A, f"mcp must be restored to digest A, got {mcp.digest}"
        assert sync.digest == DIGEST_A, f"sync must be restored to digest A, got {sync.digest}"
        assert self.persisted_image() == f"{OFFICIAL_IMAGE}:{DEFAULT_CURRENT_VERSION}@{DIGEST_A}"
        assert self.db.get_record(DEFAULT_RECORD_ID)["steps"] == DEFAULT_RECORD_STEPS, (
            f"Synthetic DB steps must equal {DEFAULT_RECORD_STEPS} after rollback, "
            f"got {self.db.get_record(DEFAULT_RECORD_ID)}"
        )
        assert self.db.schema_version == DEFAULT_SCHEMA_VERSION
        assert self.db.snapshot_hash() == self.initial_db_hash, (
            "Synthetic DB snapshot hash must equal initial value after rollback"
        )
        assert self.data_vol.file_hashes() == self.initial_data_hashes, (
            "Synthetic /data files must match initial hashes after rollback"
        )
        backup_dir_raw = status.get("last_backup_dir")
        assert isinstance(backup_dir_raw, str) and backup_dir_raw, (
            f"Usable backup path must be preserved and reported: {status}"
        )
        self.assert_backup_contains_db_and_data(Path(backup_dir_raw))
        self.assert_infra_untouched()
        self.assert_no_secrets_leaked(status)


# ===========================================================================
# Section 1: 模式与触发 (M01 - M09)
# ===========================================================================


def test_m01_manual_scheduled_check_noop_and_unchanged(tmp_path: Path) -> None:
    """M01: manual 到达周期检查时间 -> 不访问版本源，不提示，不拉取，不备份，保持原状."""
    h = UpdaterAcceptanceHarness(tmp_path, mode="manual")
    rc, status = h.run_scheduled()

    assert rc == 0
    assert h.release_source.requests == [], "manual scheduled check must not contact version source"
    assert h.runtime.notifications == [], "manual scheduled check must not emit notifications"
    h.assert_check_only(status)


def test_m02_manual_explicit_check_reports_available_0_6_1_check_only(
    tmp_path: Path,
) -> None:
    """M02: manual 显式检查 -> 返回当前版和可用版 0.6.1，仅检查."""
    h = UpdaterAcceptanceHarness(tmp_path, mode="manual")
    rc, status = h.run_check()

    assert rc == 0
    assert status.get("current_version") == DEFAULT_CURRENT_VERSION
    assert status.get("latest_version") == DEFAULT_CANDIDATE_VERSION
    assert status.get("update_available") is True
    h.assert_check_only(status)


def test_m03_manual_explicit_apply_0_6_1_uses_same_checks_and_backup(
    tmp_path: Path,
) -> None:
    """M03: manual 显式应用 0.6.1 -> 通过与自动更新相同的校验和备份，两个服务健康运行 B."""
    h = UpdaterAcceptanceHarness(tmp_path, mode="manual")
    rc, status = h.run_apply(target_version=DEFAULT_CANDIDATE_VERSION)

    assert rc == 0, f"manual explicit apply failed: {status}"
    assert status.get("outcome") == "updated"
    assert h.runtime.containers["mcp"].digest == DIGEST_B
    assert h.runtime.containers["sync"].digest == DIGEST_B
    assert h.runtime.containers["mcp"].health_status == "healthy"
    assert h.runtime.containers["sync"].health_status == "healthy"
    assert DIGEST_B in h.persisted_image()
    assert "verify_image_B" in h.events
    assert h.runtime.backup_snapshot_at_first_switch is not None
    assert h.runtime.backup_snapshot_at_first_switch["has_db_dump"] is True
    assert h.runtime.backup_snapshot_at_first_switch["has_data_backup"] is True, (
        "manual apply must complete /data backup before switching services"
    )
    backup_dir = Path(str(status.get("last_backup_dir") or ""))
    h.assert_backup_contains_db_and_data(backup_dir)
    h.assert_infra_untouched()
    h.assert_no_secrets_leaked(status)


def test_m04_unset_mode_defaults_to_notify_and_checks_only(tmp_path: Path) -> None:
    """M04: 未设置模式，触发周期检查 -> 生效模式为 notify，提示 0.6.0 可更新至 0.6.1，仅检查."""
    h = UpdaterAcceptanceHarness(tmp_path, mode=None)
    rc, status = h.run_scheduled()

    assert rc == 0
    assert status.get("mode") == "notify"
    assert status.get("update_available") is True
    text = h.combined_output(status)
    assert DEFAULT_CURRENT_VERSION in text and DEFAULT_CANDIDATE_VERSION in text
    assert len(h.runtime.notifications) == 1
    assert DEFAULT_CANDIDATE_VERSION in h.runtime.notifications[0][1]
    h.assert_check_only(status)


def test_m05_explicit_notify_scheduled_check_observes_0_6_1_check_only(
    tmp_path: Path,
) -> None:
    """M05: 显式 notify，触发周期检查 -> 可观察到 0.6.1 可用，仅检查."""
    h = UpdaterAcceptanceHarness(tmp_path, mode="notify")
    rc, status = h.run_scheduled()

    assert rc == 0
    assert status.get("mode") == "notify"
    assert status.get("update_available") is True
    assert status.get("latest_version") == DEFAULT_CANDIDATE_VERSION
    assert DEFAULT_CANDIDATE_VERSION in h.combined_output(status)
    h.assert_check_only(status)


def test_m06_notify_only_0_6_0_available_no_new_version_notice(tmp_path: Path) -> None:
    """M06: notify 仅发现 0.6.0 -> 无新版提示，仅检查."""
    same_rel = make_release_entry(version=DEFAULT_CURRENT_VERSION, digest=DIGEST_A)
    h = UpdaterAcceptanceHarness(tmp_path, mode="notify", releases=[same_rel])
    rc, status = h.run_scheduled()

    assert rc == 0
    assert status.get("update_available") is False
    assert h.runtime.notifications == [], "no new-version notification when already at 0.6.0"
    h.assert_check_only(status)


def test_m07_misspelled_mode_autoo_fails_config_without_upgrade(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """M07: 模式为拼错的 autoo -> 报配置无效，不启动升级，保持原状."""
    h = UpdaterAcceptanceHarness(tmp_path, mode="autoo")
    rc = h.mod.main(
        [
            "--compose-dir",
            str(h.compose_dir),
            "--compose-file",
            str(h.compose_file),
            "--env-file",
            str(h.env_file),
            "--state-dir",
            str(h.state_dir),
            "--json",
            "run",
            "--scheduled",
        ]
    )
    captured = capsys.readouterr()
    combined = (captured.out + "\n" + captured.err).lower()

    assert rc != 0
    assert "autoo" in combined and ("invalid" in combined or "mode" in combined)
    assert '"outcome": "updated"' not in combined
    assert h.release_source.requests == []
    h.assert_check_only(extra=captured.out + captured.err)


def test_m08_auto_version_source_timeout_fails_without_latest_fallback(
    tmp_path: Path,
) -> None:
    """M08: auto 查询版本源超时 -> 报检查失败，仅检查，不回退到 latest."""
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto", timeout_on_fetch=True)
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "timeout" in text or "http" in text or "error" in text
    assert ":latest" not in h.persisted_image()
    assert all(":latest" not in ref for ref in h.runtime.pull_calls)
    h.assert_check_only(status)


def test_m09_auto_unparseable_manifest_reports_invalid_and_checks_only(
    tmp_path: Path,
) -> None:
    """M09: auto 收到无法解析的发布清单 -> 报清单无效，仅检查."""
    corrupt_rel = make_release_entry(
        version=DEFAULT_CANDIDATE_VERSION,
        raw_manifest_bytes=b"{not-valid-json-manifest!!!",
    )
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto", releases=[corrupt_rel])
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "json" in text or "manifest" in text or "invalid" in text
    h.assert_check_only(status)


# ===========================================================================
# Section 2: 自动选择和迁移边界 (V01 - V12)
# ===========================================================================


def test_v01_auto_filters_then_selects_highest_compatible_semver_0_6_10(
    tmp_path: Path,
) -> None:
    """V01: 乱序提供兼容的 0.6.9、0.6.10，以及 0.7.0-rc.1 和要求结构 4 的 0.7.1 -> 只升级一次至 0.6.10."""
    rel_069 = make_release_entry(version="0.6.9", digest=DIGEST_069, schema_version=3)
    rel_071 = make_release_entry(version="0.7.1", digest=DIGEST_071, schema_version=4)
    rel_070rc = make_release_entry(
        version="0.7.0-rc.1",
        digest=DIGEST_070RC1,
        schema_version=3,
        prerelease=True,
    )
    rel_0610 = make_release_entry(version="0.6.10", digest=DIGEST_0610, schema_version=3)

    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        # Deliberately out of order; /releases/latest points to newest stable (0.7.1, schema 4).
        releases=[rel_069, rel_071, rel_070rc, rel_0610],
        latest_entry=rel_071,
        extra_images=[
            {"version": "0.6.9", "digest": DIGEST_069, "schema_version": 3},
            {"version": "0.6.10", "digest": DIGEST_0610, "schema_version": 3},
            {"version": "0.7.0-rc.1", "digest": DIGEST_070RC1, "schema_version": 3},
            {"version": "0.7.1", "digest": DIGEST_071, "schema_version": 4},
        ],
    )
    rc, status = h.run_scheduled()

    assert rc == 0, f"Expected auto-upgrade to 0.6.10, got rc={rc}, status={status}"
    assert status.get("outcome") == "updated"
    assert status.get("current_version") == "0.6.10"
    assert h.runtime.containers["mcp"].digest == DIGEST_0610
    assert h.runtime.containers["sync"].digest == DIGEST_0610
    assert DIGEST_0610 in h.persisted_image()
    assert len(h.runtime.pull_calls) == 1 and DIGEST_0610 in h.runtime.pull_calls[0]
    assert len(h.runtime.compose_up_calls) == 1, "Must upgrade only once directly to 0.6.10"
    for excluded_digest in (DIGEST_069, DIGEST_070RC1, DIGEST_071):
        assert all(excluded_digest not in ref for ref in h.runtime.pull_calls)
    h.assert_infra_untouched()
    h.assert_no_secrets_leaked(status)


def test_v02_auto_identifies_prerelease_even_when_source_claims_stable(
    tmp_path: Path,
) -> None:
    """V02: 仅有 0.6.1-beta.1，来源称其稳定 -> 识别预发布，仅检查."""
    fake_stable_pre = make_release_entry(
        version="0.6.1-beta.1",
        tag_name="v0.6.1-beta.1",
        digest=DIGEST_B,
        prerelease=False,  # Source falsely marks it non-prerelease!
        auto_update=True,
    )
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto", releases=[fake_stable_pre])
    rc, status = h.run_scheduled()

    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "prerelease" in text or "pre-release" in text or "预发布" in text, (
        f"Expected status/log to explicitly identify prerelease version, got: {status}"
    )
    h.assert_check_only(status)


def test_v03_auto_ignores_draft_release_check_only(tmp_path: Path) -> None:
    """V03: 仅有 0.6.1，发布记录标记为草稿 -> 不选草稿，仅检查."""
    draft_rel = make_release_entry(
        version=DEFAULT_CANDIDATE_VERSION,
        digest=DIGEST_B,
        draft=True,
    )
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto", releases=[draft_rel])
    rc, status = h.run_scheduled()

    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "draft" in text or "no_stable_release" in text or "no_eligible" in text
    h.assert_check_only(status)


def test_v04_auto_ignores_non_semver_tags_main_latest_sha_check_only(
    tmp_path: Path,
) -> None:
    """V04: 仅有 main、latest 和 sha-abc1234 -> 无合格版本，仅检查."""
    non_semver = [
        make_release_entry(version="main", tag_name="main", digest=DIGEST_B),
        make_release_entry(version="latest", tag_name="latest", digest=DIGEST_B),
        make_release_entry(version="sha-abc1234", tag_name="sha-abc1234", digest=DIGEST_B),
    ]
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        releases=non_semver,
        latest_entry=non_semver[0],
    )
    rc, status = h.run_scheduled()

    h.assert_not_reported_success(rc, status)
    assert not status.get("update_available")
    text = h.combined_output(status).lower()
    assert any(
        kw in text
        for kw in ("no_stable_release", "no_eligible", "not a strict stable", "semver")
    )
    h.assert_check_only(status)


def test_v05_auto_same_version_0_6_0_different_digest_c_does_not_replace(
    tmp_path: Path,
) -> None:
    """V05: 仅有 0.6.0，摘要变为 C -> 不同摘要不能触发同版本替换，仅检查."""
    same_ver_new_digest = make_release_entry(
        version=DEFAULT_CURRENT_VERSION,
        digest=DIGEST_C,
    )
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto", releases=[same_ver_new_digest])
    rc, status = h.run_scheduled()

    assert rc == 0
    assert status.get("update_available") is False
    h.assert_not_reported_success(rc, status)
    h.assert_check_only(status)


def test_v06_auto_older_version_0_5_9_does_not_downgrade(tmp_path: Path) -> None:
    """V06: 仅有 0.5.9 -> 不降级，仅检查."""
    older_rel = make_release_entry(version="0.5.9", digest=DIGEST_059)
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        releases=[older_rel],
        extra_images=[{"version": "0.5.9", "digest": DIGEST_059, "schema_version": 3}],
    )
    rc, status = h.run_scheduled()

    assert rc == 0
    assert status.get("update_available") is False
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "older" in text or "downgrade" in text
    h.assert_check_only(status)


def test_v07_auto_missing_compatibility_info_cannot_confirm_compat(
    tmp_path: Path,
) -> None:
    """V07: 0.6.1 缺少兼容性信息 -> 指出无法确认兼容，仅检查."""
    no_compat = make_release_entry(
        version=DEFAULT_CANDIDATE_VERSION,
        digest=DIGEST_B,
        schema_version=None,
        requires_migration=None,
    )
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto", releases=[no_compat])
    rc, status = h.run_scheduled()

    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "schema_version" in text or "compat" in text or "missing" in text
    h.assert_check_only(status)


def test_v08_auto_schema_4_required_on_local_schema_3_blocks_without_migration(
    tmp_path: Path,
) -> None:
    """V08: 0.6.1 最低要求结构 4，本地为 3 -> 指出结构不支持，仅检查，不执行初始化或迁移."""
    schema4_rel = make_release_entry(
        version=DEFAULT_CANDIDATE_VERSION,
        digest=DIGEST_B,
        schema_version=4,
        extra_manifest_fields={"min_schema_version": 4},
    )
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto", releases=[schema4_rel])
    rc, status = h.run_scheduled()

    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "schema" in text and ("mismatch" in text or "unsupported" in text or "4" in text)
    assert h.runtime.migration_calls == []
    h.assert_check_only(status)


def _make_destructive_column_drop_release() -> SyntheticReleaseEntry:
    """Candidate 0.6.1 falsely claiming compatible while planning DROP COLUMN steps."""
    return make_release_entry(
        version=DEFAULT_CANDIDATE_VERSION,
        digest=DIGEST_B,
        schema_version=DEFAULT_SCHEMA_VERSION,
        auto_update=True,
        requires_migration=False,
        extra_manifest_fields={
            "backward_compatible": True,
            "migration_plan": {
                "operations": [
                    {
                        "action": "drop_column",
                        "table": "health_records",
                        "column": "steps",
                        "sql": "ALTER TABLE public.health_records DROP COLUMN steps;",
                    }
                ]
            },
        },
    )


def test_v09_auto_blocks_release_claiming_compatible_but_dropping_required_column(
    tmp_path: Path,
) -> None:
    """V09: 0.6.1 声称兼容，但计划删除旧版必读列 -> 阻止升级，迁移调用为零，仅检查."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        releases=[_make_destructive_column_drop_release()],
    )
    rc, status = h.run_scheduled()

    h.assert_not_reported_success(rc, status)
    assert h.runtime.migration_calls == []
    text = h.combined_output(status).lower()
    assert any(
        kw in text
        for kw in ("drop", "incompat", "destructive", "backward", "migration")
    ), f"Expected incompatibility reason for DROP COLUMN plan, got: {status}"
    h.assert_check_only(status)


def test_v10_manual_apply_cannot_bypass_backward_incompatible_column_drop(
    tmp_path: Path,
) -> None:
    """V10: manual 显式应用 V09 的版本 -> 返回不兼容错误，无法通过手工操作绕过，保持原状."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="manual",
        releases=[_make_destructive_column_drop_release()],
    )
    rc, status = h.run_apply(target_version=DEFAULT_CANDIDATE_VERSION)

    assert rc != 0, f"manual apply must fail on incompatible DROP COLUMN release: {status}"
    h.assert_not_reported_success(rc, status)
    assert h.runtime.migration_calls == []
    text = h.combined_output(status).lower()
    assert any(
        kw in text
        for kw in ("drop", "incompat", "destructive", "backward", "migration")
    ), f"Expected incompatibility error in status/log, got: {status}"
    h.assert_unchanged(status)


def test_v11_auto_fails_closed_when_reading_current_schema_version_fails(
    tmp_path: Path,
) -> None:
    """V11: 读取当前结构版本失败 -> 报无法判断兼容性，仅检查."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(fail_schema_read=True),
    )
    rc, status = h.run_scheduled()

    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "schema_status_unavailable" in text or "schema" in text or "compat" in text
    h.assert_check_only(status)


def test_v12_recheck_after_successful_upgrade_is_idempotent_noop(
    tmp_path: Path,
) -> None:
    """V12: 成功升级后再次检查同一发布记录 -> 第二次无备份、拉取、迁移或重建，两个服务仍运行 B."""
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto")
    rc1, status1 = h.run_scheduled()
    assert rc1 == 0 and status1.get("outcome") == "updated", (
        f"Initial upgrade to 0.6.1@B failed: {status1}"
    )
    assert h.runtime.containers["mcp"].digest == DIGEST_B
    assert h.runtime.containers["sync"].digest == DIGEST_B

    # Snapshot counters before the second check against the exact same release record.
    pulls_before = len(h.runtime.pull_calls)
    backups_before = h.runtime.backup_db_calls
    ups_before = len(h.runtime.compose_up_calls)
    migrations_before = len(h.runtime.migration_calls)
    mcp_cid_after_first = h.runtime.containers["mcp"].container_id
    sync_cid_after_first = h.runtime.containers["sync"].container_id
    backups_root = h.state_dir / "backups"
    backup_dirs_before = (
        sorted(p.name for p in backups_root.iterdir()) if backups_root.is_dir() else []
    )

    rc2, status2 = h.run_scheduled()

    assert rc2 == 0
    assert status2.get("update_available") is False
    assert len(h.runtime.pull_calls) == pulls_before, "second check must not pull"
    assert h.runtime.backup_db_calls == backups_before, "second check must not backup"
    assert len(h.runtime.compose_up_calls) == ups_before, "second check must not recreate"
    assert len(h.runtime.migration_calls) == migrations_before, "second check must not migrate"
    backup_dirs_after = (
        sorted(p.name for p in backups_root.iterdir()) if backups_root.is_dir() else []
    )
    assert backup_dirs_after == backup_dirs_before
    assert h.runtime.containers["mcp"].container_id == mcp_cid_after_first
    assert h.runtime.containers["sync"].container_id == sync_cid_after_first
    assert h.runtime.containers["mcp"].digest == DIGEST_B
    assert h.runtime.containers["sync"].digest == DIGEST_B
    assert h.runtime.containers["mcp"].health_status == "healthy"
    assert h.runtime.containers["sync"].health_status == "healthy"
    h.assert_infra_untouched()
    h.assert_no_secrets_leaked(status2)


# ===========================================================================
# Section 3: 镜像身份与完整性 (I01 - I07)
# ===========================================================================


def test_i01_untrusted_registry_rejected_before_pull_and_backup(
    tmp_path: Path,
) -> None:
    """I01: 同名镜像来自 registry.invalid -> 拉取前拒绝来源，无备份."""
    untrusted = make_release_entry(
        version=DEFAULT_CANDIDATE_VERSION,
        image="registry.invalid/alotofganlan/mi-health-link",
        digest=DIGEST_B,
    )
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto", releases=[untrusted])
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "registry.invalid" in text or "official" in text or "image" in text
    h.assert_check_only(status)


def test_i02_missing_expected_digest_rejected_no_tag_only_install(
    tmp_path: Path,
) -> None:
    """I02: 发布记录缺少预期摘要 -> 报无法验证，不接受仅凭标签安装."""
    no_digest = make_release_entry(
        version=DEFAULT_CANDIDATE_VERSION,
        digest=None,
    )
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto", releases=[no_digest])
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "digest" in text or "missing" in text
    h.assert_check_only(status)


def test_i03_malformed_expected_digest_sha256_123_rejected_before_pull(
    tmp_path: Path,
) -> None:
    """I03: 预期摘要为 sha256:123 -> 拒绝格式错误，未拉取."""
    bad_digest = make_release_entry(
        version=DEFAULT_CANDIDATE_VERSION,
        digest="sha256:123",
    )
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto", releases=[bad_digest])
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "digest" in text
    h.assert_check_only(status)


def test_i04_registry_pull_denied_reports_failure_without_switching(
    tmp_path: Path,
) -> None:
    """I04: 仓库拒绝拉取 -> 报拉取失败，未切换服务."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(fail_pull=True),
    )
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "pull" in text or "denied" in text
    h.assert_unchanged(status)


def test_i05_inspect_pulled_image_identity_failure_prevents_switch(
    tmp_path: Path,
) -> None:
    """I05: 读取拉取后镜像身份失败 -> 报校验失败，未切换服务."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(fail_inspect_target=True),
    )
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "inspect" in text or "verify" in text or "digest" in text
    h.assert_unchanged(status)


def test_i06_digest_mismatch_expected_b_actual_c_prevents_switch(
    tmp_path: Path,
) -> None:
    """I06: 预期 B，实际为 C -> 指出摘要不匹配，未切换服务."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(pull_returns_digest=DIGEST_C),
    )
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "digest" in text and (
        "mismatch" in text or "not contain" in text or DIGEST_B in text or DIGEST_C in text
    )
    h.assert_unchanged(status)


def test_i07_tag_repointed_to_c_after_verifying_b_keeps_running_verified_b(
    tmp_path: Path,
) -> None:
    """I07: 验证 B 后，标签重新指向 C -> 两个服务实际使用已验证的 B，重建时不再按浮动标签解析."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(repoint_tag_after_verify=(DEFAULT_CANDIDATE_VERSION, DIGEST_C)),
    )
    rc, status = h.run_scheduled()

    assert rc == 0, f"Expected upgrade to verified digest B, got: {status}"
    assert status.get("outcome") == "updated"
    assert f"tag_repointed:{DEFAULT_CANDIDATE_VERSION}->{DIGEST_C}" in h.events
    assert h.runtime.containers["mcp"].digest == DIGEST_B
    assert h.runtime.containers["sync"].digest == DIGEST_B
    assert f"@{DIGEST_B}" in h.persisted_image(), (
        f"Persisted MI_HEALTH_IMAGE must pin digest B, got: {h.persisted_image()!r}"
    )

    # Simulate a later recreate from the persisted config while floating tag points to C.
    recreate_res = h.runtime.run_cmd(
        [
            "docker",
            "compose",
            "-f",
            str(h.compose_file),
            "--env-file",
            str(h.env_file),
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--force-recreate",
            "mcp",
            "sync",
        ],
        cwd=h.compose_dir,
    )
    assert recreate_res.returncode == 0
    assert h.runtime.containers["mcp"].digest == DIGEST_B, (
        "Recreating mcp must stay pinned to verified digest B, never floating tag C"
    )
    assert h.runtime.containers["sync"].digest == DIGEST_B, (
        "Recreating sync must stay pinned to verified digest B, never floating tag C"
    )
    h.assert_infra_untouched()
    h.assert_no_secrets_leaked(status)


# ===========================================================================
# Section 4: 备份、切换和恢复 (B01 - B05, R01 - R06)
# ===========================================================================


def test_b01_happy_path_enforces_order_persists_b_and_protects_infra(
    tmp_path: Path,
) -> None:
    """B01: 默认候选，所有依赖成功 -> 验证 B -> 完成备份 -> 切换两服务 -> 双健康 -> 成功；持久为 B，不动 PG/Keycloak."""
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto")
    rc, status = h.run_scheduled()

    assert rc == 0, f"Expected happy-path auto upgrade to succeed, got: {status}"
    assert status.get("outcome") == "updated"
    h.events.append("report_success")

    # Verify strict required ordering: verify B < backup complete < switch < dual health < report success.
    assert "verify_image_B" in h.events, f"Missing verify_image_B event: {h.events}"
    assert "db_backup_verified" in h.events, f"Missing db_backup_verified event: {h.events}"
    switch_event = f"switch_services:{DIGEST_B}"
    assert switch_event in h.events, f"Missing {switch_event} event: {h.events}"
    assert "dual_health_pass" in h.events, f"Missing dual_health_pass event: {h.events}"

    idx_verify = h.events.index("verify_image_B")
    idx_backup = h.events.index("db_backup_verified")
    idx_switch = h.events.index(switch_event)
    idx_health = h.events.index("dual_health_pass")
    idx_report = h.events.index("report_success")

    assert idx_verify < idx_backup, (
        f"Image digest B must be verified BEFORE completing backup; events={h.events}"
    )
    assert idx_backup < idx_switch, (
        f"Backup must complete BEFORE switching services; events={h.events}"
    )
    assert idx_switch < idx_health < idx_report, (
        f"Expected switch < dual_health < report_success; events={h.events}"
    )

    # Confirm both DB and /data backup completed before first cutover mutation.
    assert h.runtime.backup_snapshot_at_first_switch is not None
    assert h.runtime.backup_snapshot_at_first_switch["has_db_dump"] is True
    assert h.runtime.backup_snapshot_at_first_switch["has_data_backup"] is True, (
        "Complete /data backup must exist before first service switch"
    )
    backup_dir = Path(str(status.get("last_backup_dir") or ""))
    h.assert_backup_contains_db_and_data(backup_dir)

    # Persistent choice is B, both services healthy on B, data intact, infra untouched.
    assert f"@{DIGEST_B}" in h.persisted_image()
    assert h.runtime.containers["mcp"].digest == DIGEST_B
    assert h.runtime.containers["sync"].digest == DIGEST_B
    assert h.runtime.containers["mcp"].health_status == "healthy"
    assert h.runtime.containers["sync"].health_status == "healthy"
    assert h.db.get_record(DEFAULT_RECORD_ID)["steps"] == DEFAULT_RECORD_STEPS
    assert h.db.schema_version == DEFAULT_SCHEMA_VERSION
    assert h.data_vol.file_hashes() == h.initial_data_hashes
    h.assert_infra_untouched()
    h.assert_no_secrets_leaked(status)


def test_b02_backup_restores_db_data_and_old_image_ref_to_blank_target(
    tmp_path: Path,
) -> None:
    """B02: 正常升级后将备份恢复到空白临时目标 -> 恢复 id=42/1234/结构3、/data 凭据与状态摘要、旧镜像 A 与原配置."""
    h = UpdaterAcceptanceHarness(tmp_path, mode="auto")
    rc, status = h.run_scheduled()
    assert rc == 0 and status.get("outcome") == "updated", f"Upgrade failed: {status}"

    backup_dir_raw = status.get("last_backup_dir")
    assert isinstance(backup_dir_raw, str) and backup_dir_raw
    backup_dir = Path(backup_dir_raw)
    h.assert_backup_contains_db_and_data(backup_dir)

    # Create completely blank temporary restore targets.
    blank_compose_dir = tmp_path / "restore_target_stack"
    blank_compose_dir.mkdir(parents=True, exist_ok=True)
    blank_data_dir = tmp_path / "restore_target_data"
    blank_data_dir.mkdir(parents=True, exist_ok=True)
    blank_db = SyntheticDatabase(tmp_path / "restore_target_pg" / "db.json", blank=True)

    # Invoke real updater restore entrypoint (fails explicitly if missing).
    h.restore_backup_to(
        backup_dir,
        target_compose_dir=blank_compose_dir,
        target_data_dir=blank_data_dir,
        target_db=blank_db,
    )

    # Verify restored DB matches record 42, steps 1234, schema 3, and original hash.
    restored_rec = blank_db.get_record(DEFAULT_RECORD_ID)
    assert restored_rec is not None and restored_rec["steps"] == DEFAULT_RECORD_STEPS
    assert blank_db.schema_version == DEFAULT_SCHEMA_VERSION
    assert blank_db.snapshot_hash() == h.initial_db_hash

    # Verify restored /data credentials & state match original SHA-256 hashes.
    restored_data = SyntheticDataVolume(blank_data_dir, blank=True)
    assert restored_data.file_hashes() == h.initial_data_hashes

    # Verify restored config locates old image A and matches original config.
    restored_env = blank_compose_dir / ".env"
    restored_compose = blank_compose_dir / "docker-compose.yml"
    assert restored_env.is_file() and restored_compose.is_file()
    restored_env_vals = h.mod.parse_env_file(restored_env)
    assert restored_env_vals.get("MI_HEALTH_IMAGE") == (
        f"{OFFICIAL_IMAGE}:{DEFAULT_CURRENT_VERSION}@{DIGEST_A}"
    )
    assert _sha256_path(restored_env) == h.initial_env_sha256
    assert _sha256_path(restored_compose) == h.initial_compose_sha256
    h.assert_no_secrets_leaked(status)


def test_b03_db_export_failure_aborts_and_never_marks_partial_backup_recoverable(
    tmp_path: Path,
) -> None:
    """B03: 数据库导出失败 -> 报备份失败，保持原状，残缺产物不可标为可恢复."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(fail_db_export=True),
    )
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert "backup" in text or "pg_dump" in text
    assert not status.get("last_backup_dir"), (
        f"Failed backup must not be reported as last_backup_dir: {status}"
    )
    state_path = h.state_dir / "state.json"
    if state_path.is_file():
        state_data = json.loads(state_path.read_text(encoding="utf-8"))
        assert not state_data.get("last_backup_dir")

    backups_root = h.state_dir / "backups"
    if backups_root.is_dir():
        for bdir in backups_root.iterdir():
            if not bdir.is_dir():
                continue
            manifest_file = bdir / "backup-manifest.json"
            if manifest_file.is_file():
                manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
                assert manifest.get("recoverable") is False or manifest.get("complete") is False, (
                    f"Partial backup dir {bdir} must not have a valid recoverable manifest"
                )
            dump_file = bdir / "db.dump"
            assert not dump_file.is_file(), (
                f"Corrupt partial db.dump must be removed on export failure: {dump_file}"
            )

    h.assert_unchanged(status)


def test_b04_data_backup_enospc_aborts_incomplete_and_unchanged(
    tmp_path: Path,
) -> None:
    """B04: 数据库已导出，写入 /data 备份时空间耗尽 -> 中止并指出备份不完整，保持原状."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(fail_data_backup_enospc=True),
    )
    rc, status = h.run_scheduled()

    assert h.runtime.db_dumped_ok is True, "Expected DB export to run before /data backup"
    assert h.runtime.data_backup_attempted is True, (
        "Updater never attempted to back up /data; cannot detect /data ENOSPC failure"
    )
    assert rc != 0
    h.assert_not_reported_success(rc, status)
    text = h.combined_output(status).lower()
    assert any(
        kw in text
        for kw in ("space", "enospc", "incomplete", "backup", "data")
    ), f"Expected incomplete backup / ENOSPC reason, got: {status}"
    assert not status.get("last_backup_dir")
    h.assert_unchanged(status)


def test_b05_zero_byte_backup_with_exit_zero_fails_verification_before_switch(
    tmp_path: Path,
) -> None:
    """B05: 备份命令返回成功但产物为空或截断（零字节） -> 校验失败，保持原状，未进入切换."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(zero_byte_db_export=True),
    )
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    assert "db_backup_zero_bytes" in h.events
    text = h.combined_output(status).lower()
    assert "empty" in text or "verif" in text or "backup" in text
    assert h.runtime.compose_up_calls == [], "Must not enter service switch after empty backup"
    h.assert_unchanged(status)


def test_r01_partial_switch_mcp_on_b_sync_recreate_fails_rolls_back(
    tmp_path: Path,
) -> None:
    """R01: mcp 已切至 B，sync 重建失败 -> 撤销部分切换，回滚成功."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(fail_sync_recreate_on_target=True),
    )
    rc, status = h.run_scheduled()

    assert "sync_recreate_failed" in h.events
    h.assert_rollback_succeeded(rc, status)


def test_r02_new_mcp_returns_503_until_deadline_then_rolls_back(
    tmp_path: Path,
) -> None:
    """R02: 新 MCP 持续返回 503，sync 正常 -> 期限内不报成功，到期回滚成功."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(mcp_503_on_target=True),
        health_timeout_seconds=15,
    )
    rc, status = h.run_scheduled()

    assert h.runtime.switch_time_monotonic is not None
    assert h.runtime.rollback_time_monotonic is not None
    elapsed = h.runtime.rollback_time_monotonic - h.runtime.switch_time_monotonic
    assert elapsed >= h.health_timeout_seconds, (
        f"Expected readiness timeout ({h.health_timeout_seconds}s) via virtual clock, got {elapsed}s"
    )
    h.assert_rollback_succeeded(rc, status)


def test_r03_old_sync_heartbeat_cannot_validate_new_sync_rolls_back_on_timeout(
    tmp_path: Path,
) -> None:
    """R03: 新 MCP 正常，新 sync 无心跳，旧容器曾有心跳 -> 旧心跳不能证明新服务可用，到期回滚成功."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(sync_no_heartbeat_on_target=True),
        health_timeout_seconds=15,
    )
    assert h.runtime.legacy_sync_heartbeat_file.is_file()
    rc, status = h.run_scheduled()

    assert h.runtime.switch_time_monotonic is not None
    assert h.runtime.rollback_time_monotonic is not None
    elapsed = h.runtime.rollback_time_monotonic - h.runtime.switch_time_monotonic
    assert elapsed >= h.health_timeout_seconds, (
        f"Old sync heartbeat must not satisfy new sync readiness; expected >={h.health_timeout_seconds}s, got {elapsed}s"
    )
    h.assert_rollback_succeeded(rc, status)


def test_r04_post_switch_db_and_data_corruption_then_exit_restores_from_backup(
    tmp_path: Path,
) -> None:
    """R04: 切换后合成步数变为 0，状态文件损坏，随后新服务退出 -> 从本次备份恢复，回滚成功，实际读回 1234 和原文件摘要."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(corrupt_and_exit_on_target=True),
    )
    rc, status = h.run_scheduled()

    assert "post_switch_corruption_and_exit" in h.events
    assert h.db.get_record(DEFAULT_RECORD_ID)["steps"] == DEFAULT_RECORD_STEPS, (
        f"Rollback must restore synthetic DB from pre-update backup (expected steps={DEFAULT_RECORD_STEPS}, "
        f"got {h.db.get_record(DEFAULT_RECORD_ID)})"
    )
    assert h.data_vol.file_hashes() == h.initial_data_hashes, (
        "Rollback must restore synthetic /data files from pre-update backup"
    )
    h.assert_rollback_succeeded(rc, status)


def test_r05_service_fail_and_db_restore_fail_marks_manual_intervention_blocks_retry_b(
    tmp_path: Path,
) -> None:
    """R05: 新服务失败，恢复数据库也失败 -> 分别报告升级及恢复失败，标记需人工干预，保留备份和 A 的标识，不再自动尝试 B."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(exit_on_target=True, fail_db_restore=True),
    )
    rc1, status1 = h.run_scheduled()

    assert rc1 != 0
    h.assert_not_reported_success(rc1, status1)
    assert h.runtime.db_restore_calls >= 1, (
        "Rollback did not attempt database restore when recovering from failed upgrade"
    )
    assert status1.get("rollback_succeeded") is not True
    assert status1.get("outcome") != "rolled_back"

    text1 = h.combined_output(status1).lower()
    # Must separately report BOTH upgrade failure and DB restore failure.
    assert any(kw in text1 for kw in ("update", "upgrade", "health", "exited", "service")), (
        f"Must report upgrade failure cause: {status1}"
    )
    assert any(kw in text1 for kw in ("restore", "pg_restore", "database")) and (
        "fail" in text1 or "error" in text1
    ), f"Must separately report database restore failure: {status1}"
    assert (
        status1.get("manual_intervention_required") is True
        or "manual" in text1
        or "intervention" in text1
        or "人工干预" in text1
    ), f"Must mark manual intervention required: {status1}"

    # Must preserve backup and identifier of old image A.
    backup_dir_raw = status1.get("last_backup_dir")
    assert isinstance(backup_dir_raw, str) and backup_dir_raw
    backup_dir = Path(backup_dir_raw)
    assert backup_dir.is_dir() and (backup_dir / "db.dump").is_file()
    assert DIGEST_A in h.combined_output(status1) or (
        DIGEST_A in (backup_dir / ".env").read_text(encoding="utf-8")
    )
    h.assert_no_secrets_leaked(status1)

    # Second auto run with the exact same release B MUST NOT automatically retry B.
    pulls_before = len(h.runtime.pull_calls)
    ups_before = len(h.runtime.compose_up_calls)
    rc2, status2 = h.run_scheduled()

    h.assert_not_reported_success(rc2, status2)
    assert len(h.runtime.pull_calls) == pulls_before, (
        "Updater must not automatically pull/retry B while manual intervention is required"
    )
    assert len(h.runtime.compose_up_calls) == ups_before, (
        "Updater must not automatically redeploy B while manual intervention is required"
    )
    h.assert_no_secrets_leaked(status2)


def test_r06_old_image_unhealthy_after_rollback_reports_unrecovered_and_keeps_materials(
    tmp_path: Path,
) -> None:
    """R06: 新服务失败，旧镜像重启后 /health 仍失败 -> 报回滚未恢复健康，保留恢复材料，禁止报恢复成功."""
    h = UpdaterAcceptanceHarness(
        tmp_path,
        mode="auto",
        faults=FaultPlan(exit_on_target=True, old_mcp_503_after_rollback=True),
        health_timeout_seconds=15,
    )
    rc, status = h.run_scheduled()

    assert rc != 0
    h.assert_not_reported_success(rc, status)
    assert status.get("outcome") != "rolled_back"
    assert status.get("rollback_succeeded") is False, (
        f"Must explicitly report rollback did not recover health: {status}"
    )
    text = h.combined_output(status).lower()
    assert "rollback=succeeded" not in text
    assert any(
        kw in text
        for kw in ("rollback_failed", "did not recover", "rollback=failed", "503", "unhealthy")
    )

    # Recovery materials must remain preserved on disk.
    backup_dir_raw = status.get("last_backup_dir")
    assert isinstance(backup_dir_raw, str) and backup_dir_raw
    backup_dir = Path(backup_dir_raw)
    h.assert_backup_contains_db_and_data(backup_dir)
    assert (backup_dir / ".env").is_file()
    assert DIGEST_A in (backup_dir / ".env").read_text(encoding="utf-8")
    h.assert_infra_untouched()
    h.assert_no_secrets_leaked(status)


# ===========================================================================
# Section 5: 发布标签离线验收 (P01 - P06)
# Strict offline YAML & GitHub Actions expression evaluator for docker.yml
# ===========================================================================


class WorkflowParseError(AssertionError):
    """Raised when `.github/workflows/docker.yml` contains unparseable YAML."""


class WorkflowExpressionError(AssertionError):
    """Raised when a GitHub Actions expression cannot be parsed or evaluated."""


def _strip_yaml_comment(text: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or text[idx - 1].isspace():
                return text[:idx].rstrip()
    return text.rstrip()


def _parse_yaml_scalar(raw: str) -> Any:
    s = raw.strip()
    if s == "" or s in {"null", "~"}:
        return None
    if s == "true":
        return True
    if s == "false":
        return False
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return bytes(s[1:-1], "utf-8").decode("unicode_escape")
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        buf: list[str] = []
        in_s = False
        in_d = False
        for ch in inner:
            if ch == "'" and not in_d:
                in_s = not in_s
                buf.append(ch)
            elif ch == '"' and not in_s:
                in_d = not in_d
                buf.append(ch)
            elif ch == "," and not in_s and not in_d:
                items.append(_parse_yaml_scalar("".join(buf)))
                buf = []
            else:
                buf.append(ch)
        if buf:
            items.append(_parse_yaml_scalar("".join(buf)))
        return items
    if s.startswith("{") and s.endswith("}"):
        if s == "{}":
            return {}
        raise WorkflowParseError(f"Unsupported inline YAML mapping: {s!r}")
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    return s


def _split_yaml_key_val(content: str, lineno: int) -> tuple[str, str]:
    in_single = False
    in_double = False
    for idx, ch in enumerate(content):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(content) or content[idx + 1].isspace():
                key = content[:idx].strip()
                if len(key) >= 2 and key[0] == key[-1] and key[0] in {"'", '"'}:
                    key = key[1:-1]
                val = content[idx + 1 :].strip()
                return key, val
    raise WorkflowParseError(f"Line {lineno}: expected YAML key: value, got {content!r}")


def parse_workflow_yaml(text: str) -> dict[str, Any]:
    """Strict stdlib YAML parser for GitHub Actions workflows (fails on unparseable syntax)."""
    raw_lines = text.splitlines()

    def _next_non_empty(idx: int) -> int:
        while idx < len(raw_lines):
            raw = raw_lines[idx]
            if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
                raise WorkflowParseError(f"Line {idx + 1}: tabs in YAML indentation")
            stripped = _strip_yaml_comment(raw).strip()
            if stripped:
                return idx
            idx += 1
        return idx

    def _indent_of(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    def _parse_block_scalar(start_idx: int, parent_indent: int, style: str) -> tuple[str, int]:
        if style not in {"|", "|-", "|+", ">", ">-", ">+"}:
            raise WorkflowParseError(
                f"Line {start_idx}: unsupported block scalar header {style!r}"
            )
        block_indent: int | None = None
        collected: list[str] = []
        idx = start_idx
        while idx < len(raw_lines):
            line = raw_lines[idx]
            if not line.strip():
                collected.append("")
                idx += 1
                continue
            ind = _indent_of(line)
            if ind <= parent_indent:
                break
            if block_indent is None:
                block_indent = ind
            if ind < block_indent:
                break
            collected.append(line[block_indent:])
            idx += 1

        while collected and collected[-1] == "" and style.endswith("-"):
            collected.pop()
        if style.startswith(">"):
            out = " ".join(part.strip() for part in collected if part.strip())
        else:
            out = "\n".join(collected)
            if not style.endswith("-"):
                out += "\n"
        return out, idx

    def _parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        idx = _next_non_empty(idx)
        if idx >= len(raw_lines):
            return None, idx
        first_indent = _indent_of(raw_lines[idx])
        if first_indent < min_indent:
            return None, idx
        first_content = _strip_yaml_comment(raw_lines[idx])[first_indent:]
        if first_content == "-" or first_content.startswith("- "):
            return _parse_list(idx, first_indent)
        return _parse_mapping(idx, first_indent)

    def _parse_list(idx: int, list_indent: int) -> tuple[list[Any], int]:
        items: list[Any] = []
        while idx < len(raw_lines):
            idx = _next_non_empty(idx)
            if idx >= len(raw_lines):
                break
            line = raw_lines[idx]
            ind = _indent_of(line)
            if ind < list_indent:
                break
            if ind > list_indent:
                raise WorkflowParseError(
                    f"Line {idx + 1}: unexpected indentation {ind} inside sequence at {list_indent}"
                )
            content = _strip_yaml_comment(line)[ind:]
            if not (content == "-" or content.startswith("- ")):
                break
            rest = content[1:].lstrip(" ")
            item_indent = ind + 2
            if not rest:
                val, idx = _parse_block(idx + 1, ind + 1)
                items.append(val)
                continue

            # Check if inline mapping starts on same line as `- key: val`.
            is_mapping_item = False
            try:
                _split_yaml_key_val(rest, idx + 1)
                is_mapping_item = True
            except WorkflowParseError:
                is_mapping_item = False

            if is_mapping_item:
                key, val_str = _split_yaml_key_val(rest, idx + 1)
                item_dict: dict[str, Any] = {}
                if val_str in {"|", "|-", "|+", ">", ">-", ">+"}:
                    val, idx = _parse_block_scalar(idx + 1, item_indent, val_str)
                elif val_str == "":
                    val, idx = _parse_block(idx + 1, item_indent + 1)
                else:
                    val = _parse_yaml_scalar(val_str)
                    idx += 1
                item_dict[key] = val

                # Parse remaining sibling keys belonging to this list-item mapping.
                next_idx = _next_non_empty(idx)
                if next_idx < len(raw_lines) and _indent_of(raw_lines[next_idx]) >= item_indent:
                    extra, idx = _parse_mapping(next_idx, _indent_of(raw_lines[next_idx]))
                    item_dict.update(extra)
                items.append(item_dict)
            else:
                items.append(_parse_yaml_scalar(rest))
                idx += 1
        return items, idx

    def _parse_mapping(idx: int, map_indent: int) -> tuple[dict[str, Any], int]:
        mapping: dict[str, Any] = {}
        while idx < len(raw_lines):
            idx = _next_non_empty(idx)
            if idx >= len(raw_lines):
                break
            line = raw_lines[idx]
            ind = _indent_of(line)
            if ind < map_indent:
                break
            if ind > map_indent:
                raise WorkflowParseError(
                    f"Line {idx + 1}: unexpected indentation {ind} inside mapping at {map_indent}"
                )
            content = _strip_yaml_comment(line)[ind:]
            if content == "-" or content.startswith("- "):
                break
            key, val_str = _split_yaml_key_val(content, idx + 1)
            if val_str in {"|", "|-", "|+", ">", ">-", ">+"}:
                val, idx = _parse_block_scalar(idx + 1, ind, val_str)
            elif val_str == "":
                next_idx = _next_non_empty(idx + 1)
                if next_idx < len(raw_lines) and _indent_of(raw_lines[next_idx]) > ind:
                    val, idx = _parse_block(next_idx, ind + 1)
                else:
                    val = None
                    idx += 1
            else:
                val = _parse_yaml_scalar(val_str)
                idx += 1
            mapping[key] = val
        return mapping, idx

    parsed, end_idx = _parse_block(0, 0)
    if _next_non_empty(end_idx) < len(raw_lines):
        raise WorkflowParseError(
            f"Trailing unparsed YAML starting at line {end_idx + 1}"
        )
    if not isinstance(parsed, dict):
        raise WorkflowParseError("Workflow root must be a YAML mapping")
    return parsed


# --- Strict GitHub Actions expression parser & evaluator ---

_EXPR_TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<STRING>'(?:''|[^'])*') |
        (?P<OP>==|!=|&&|\|\||!|\(|\)|,) |
        (?P<NUM>-?\d+(?:\.\d+)?) |
        (?P<IDENT>[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*)
    )
    """,
    re.VERBOSE,
)
_INTERP_RE = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)


def _tokenize_gha_expr(expr: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(expr):
        if expr[pos].isspace():
            pos += 1
            continue
        m = _EXPR_TOKEN_RE.match(expr, pos)
        if not m:
            raise WorkflowExpressionError(
                f"Unparseable GitHub Actions expression token at {expr[pos:]!r} in {expr!r}"
            )
        kind = m.lastgroup
        assert kind is not None
        tokens.append((kind, m.group(kind)))
        pos = m.end()
    return tokens


def _gha_truthy(val: Any) -> bool:
    if val is None or val is False or val == 0 or val == "":
        return False
    return True


def _gha_eq(left: Any, right: Any) -> bool:
    if isinstance(left, str) and isinstance(right, str):
        return left.lower() == right.lower()
    if isinstance(left, bool) and isinstance(right, bool):
        return left is right
    if left is None or right is None:
        return left is None and right is None
    return str(left).lower() == str(right).lower()


class _GhaExprParser:
    def __init__(self, tokens: Sequence[tuple[str, str]], ctx: Mapping[str, Any], raw: str) -> None:
        self.tokens = list(tokens)
        self.pos = 0
        self.ctx = ctx
        self.raw = raw

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _consume(self, expected_val: str | None = None) -> tuple[str, str]:
        tok = self._peek()
        if tok is None:
            raise WorkflowExpressionError(
                f"Unexpected end of GitHub Actions expression: {self.raw!r}"
            )
        if expected_val is not None and tok[1] != expected_val:
            raise WorkflowExpressionError(
                f"Expected {expected_val!r}, got {tok[1]!r} in expression: {self.raw!r}"
            )
        self.pos += 1
        return tok

    def parse(self) -> Any:
        val = self._parse_or()
        if self._peek() is not None:
            raise WorkflowExpressionError(
                f"Trailing tokens {self.tokens[self.pos:]!r} in expression: {self.raw!r}"
            )
        return val

    def _parse_or(self) -> Any:
        left = self._parse_and()
        while self._peek() == ("OP", "||"):
            self._consume("||")
            right = self._parse_and()
            left = left if _gha_truthy(left) else right
        return left

    def _parse_and(self) -> Any:
        left = self._parse_eq()
        while self._peek() == ("OP", "&&"):
            self._consume("&&")
            right = self._parse_eq()
            left = right if _gha_truthy(left) else left
        return left

    def _parse_eq(self) -> Any:
        left = self._parse_unary()
        while self._peek() in {("OP", "=="), ("OP", "!=")}:
            _, op = self._consume()
            right = self._parse_unary()
            eq = _gha_eq(left, right)
            left = eq if op == "==" else not eq
        return left

    def _parse_unary(self) -> Any:
        if self._peek() == ("OP", "!"):
            self._consume("!")
            return not _gha_truthy(self._parse_unary())
        return self._parse_primary()

    def _parse_primary(self) -> Any:
        tok = self._peek()
        if tok is None:
            raise WorkflowExpressionError(f"Empty expression segment in {self.raw!r}")
        kind, val = tok
        if kind == "OP" and val == "(":
            self._consume("(")
            inner = self._parse_or()
            self._consume(")")
            return inner
        if kind == "STRING":
            self._consume()
            return val[1:-1].replace("''", "'")
        if kind == "NUM":
            self._consume()
            return float(val) if "." in val else int(val)
        if kind == "IDENT":
            self._consume()
            if self._peek() == ("OP", "("):
                return self._parse_call(val)
            if val == "true":
                return True
            if val == "false":
                return False
            if val == "null":
                return None
            return self._resolve_context(val)
        raise WorkflowExpressionError(
            f"Unexpected token {tok!r} in expression: {self.raw!r}"
        )

    def _parse_call(self, fn_name: str) -> Any:
        self._consume("(")
        args: list[Any] = []
        if self._peek() != ("OP", ")"):
            while True:
                args.append(self._parse_or())
                if self._peek() == ("OP", ","):
                    self._consume(",")
                else:
                    break
        self._consume(")")
        lname = fn_name.lower()
        if lname == "startswith" and len(args) == 2:
            return str(args[0]).lower().startswith(str(args[1]).lower())
        if lname == "endswith" and len(args) == 2:
            return str(args[0]).lower().endswith(str(args[1]).lower())
        if lname == "contains" and len(args) == 2:
            if isinstance(args[0], (list, tuple, set)):
                return any(_gha_eq(item, args[1]) for item in args[0])
            return str(args[1]).lower() in str(args[0]).lower()
        if lname == "format" and len(args) >= 1:
            template = str(args[0])
            for idx, arg in enumerate(args[1:]):
                template = template.replace(f"{{{idx}}}", str(arg))
            return template
        if lname == "success" and len(args) == 0:
            return bool(self.ctx.get("__success__", True))
        if lname == "always" and len(args) == 0:
            return True
        if lname == "failure" and len(args) == 0:
            return not bool(self.ctx.get("__success__", True))
        raise WorkflowExpressionError(
            f"Unsupported GitHub Actions function {fn_name!r} with {len(args)} args in {self.raw!r}"
        )

    def _resolve_context(self, dotted: str) -> Any:
        parts = dotted.split(".")
        root = parts[0]
        if root not in {"github", "env", "needs", "steps", "inputs", "secrets", "runner"}:
            raise WorkflowExpressionError(
                f"Unknown GitHub Actions context root {root!r} in {self.raw!r}"
            )
        cur: Any = self.ctx.get(root)
        for seg in parts[1:]:
            if isinstance(cur, Mapping) and seg in cur:
                cur = cur[seg]
            else:
                return ""
        return cur


def eval_gha_expression(expr: str, ctx: Mapping[str, Any]) -> Any:
    cleaned = expr.strip()
    if cleaned.startswith("${{") and cleaned.endswith("}}"):
        cleaned = cleaned[3:-2].strip()
    tokens = _tokenize_gha_expr(cleaned)
    return _GhaExprParser(tokens, ctx, expr).parse()


def interpolate_gha_string(value: Any, ctx: Mapping[str, Any]) -> Any:
    if not isinstance(value, str):
        return value
    if "${{" not in value:
        return value
    # Single full expression preserves bool/non-string type if needed.
    stripped = value.strip()
    if stripped.startswith("${{") and stripped.endswith("}}") and stripped.count("${{") == 1:
        return eval_gha_expression(stripped[3:-2], ctx)

    def _repl(match: re.Match[str]) -> str:
        res = eval_gha_expression(match.group(1), ctx)
        if isinstance(res, bool):
            return "true" if res else "false"
        return "" if res is None else str(res)

    rendered = _INTERP_RE.sub(_repl, value)
    if "${{" in rendered:
        raise WorkflowExpressionError(
            f"Unresolved expression remained after interpolation: {rendered!r}"
        )
    return rendered


@dataclass
class WorkflowPublishPlan:
    triggered: bool
    publish_jobs_ran: list[str]
    pushed_image_refs: list[str]
    pushed_tags: set[str]
    failed_jobs: list[str]


def _gha_glob_match(pattern: str, value: str) -> bool:
    # GitHub Actions path/ref glob: '*' matches anything except '/', '**' matches anything.
    regex_parts: list[str] = ["^"]
    idx = 0
    while idx < len(pattern):
        if pattern[idx : idx + 2] == "**":
            regex_parts.append(".*")
            idx += 2
        elif pattern[idx] == "*":
            regex_parts.append("[^/]*")
            idx += 1
        else:
            regex_parts.append(re.escape(pattern[idx]))
            idx += 1
    regex_parts.append("$")
    return re.match("".join(regex_parts), value) is not None


def _matches_on_trigger(
    on_block: Mapping[str, Any],
    *,
    event_name: str,
    ref: str,
    base_ref: str | None = None,
) -> bool:
    if event_name not in on_block:
        return False
    cfg = on_block[event_name]
    if cfg is None:
        return True
    if not isinstance(cfg, Mapping):
        raise WorkflowParseError(f"Unsupported trigger config for {event_name!r}: {cfg!r}")
    if event_name == "workflow_dispatch":
        return True
    if event_name == "pull_request":
        branches = cfg.get("branches")
        if not branches:
            return True
        target = base_ref or ""
        return any(_gha_glob_match(str(pat), target) for pat in branches)
    if event_name == "push":
        if ref.startswith("refs/heads/"):
            branch = ref[len("refs/heads/") :]
            branches = cfg.get("branches") or []
            return any(_gha_glob_match(str(pat), branch) for pat in branches)
        if ref.startswith("refs/tags/"):
            tag = ref[len("refs/tags/") :]
            tags = cfg.get("tags") or []
            return any(_gha_glob_match(str(pat), tag) for pat in tags)
        return False
    return False


def _evaluate_metadata_action(
    with_block: Mapping[str, Any],
    ctx: Mapping[str, Any],
) -> dict[str, str]:
    """Offline evaluator for `docker/metadata-action@v*` explicit and implicit (`latest`) tags."""
    raw_images = str(interpolate_gha_string(with_block.get("images", ""), ctx))
    images = [ln.strip().lower() for ln in raw_images.splitlines() if ln.strip()]
    if not images:
        raise WorkflowParseError("docker/metadata-action missing 'images' input")

    # Parse flavor (default latest=auto per docker/metadata-action spec).
    flavor_latest = "auto"
    raw_flavor = str(interpolate_gha_string(with_block.get("flavor", ""), ctx) or "")
    for line in raw_flavor.splitlines():
        item = line.strip()
        if not item:
            continue
        if item.startswith("latest="):
            flavor_latest = item.split("=", 1)[1].strip().lower()

    raw_tags = str(interpolate_gha_string(with_block.get("tags", ""), ctx) or "")
    github = ctx["github"]
    ref = str(github["ref"])
    sha = str(github["sha"])
    event_name = str(github["event_name"])

    generated_tags: list[str] = []
    highest_priority_latest_candidate = False
    resolved_version = ""

    semver_re = re.compile(
        r"^v?(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
        r"(?:-(?P<prerelease>[0-9A-Za-z.-]+))?$"
    )

    for line in raw_tags.splitlines():
        entry = line.strip()
        if not entry:
            continue
        kv: dict[str, str] = {}
        for part in entry.split(","):
            if "=" not in part:
                raise WorkflowExpressionError(
                    f"Unparseable metadata-action tag directive: {entry!r}"
                )
            k, v = part.split("=", 1)
            kv[k.strip()] = v.strip()

        enable_raw = kv.get("enable", "true").lower()
        if enable_raw in {"false", "0", ""}:
            continue
        if enable_raw not in {"true", "1"}:
            raise WorkflowExpressionError(
                f"Unparseable metadata-action enable value: {enable_raw!r}"
            )

        tag_type = kv.get("type")
        if tag_type == "ref":
            ev = kv.get("event")
            if ev == "branch" and ref.startswith("refs/heads/"):
                branch = ref[len("refs/heads/") :]
                generated_tags.append(branch)
                if not resolved_version:
                    resolved_version = branch
            elif ev == "tag" and ref.startswith("refs/tags/"):
                tag = ref[len("refs/tags/") :]
                generated_tags.append(tag)
                if not resolved_version:
                    resolved_version = tag
        elif tag_type == "semver":
            if ref.startswith("refs/tags/"):
                tag = ref[len("refs/tags/") :]
                m = semver_re.match(tag)
                if m:
                    major, minor, patch = m.group("major"), m.group("minor"), m.group("patch")
                    pre = m.group("prerelease")
                    full_ver = f"{major}.{minor}.{patch}" + (f"-{pre}" if pre else "")
                    pattern = kv.get("pattern", "{{version}}")
                    if pre and pattern in {"{{major}}.{{minor}}", "{{major}}"}:
                        continue
                    rendered = (
                        pattern.replace("{{version}}", full_ver)
                        .replace("{{major}}", major)
                        .replace("{{minor}}", minor)
                        .replace("{{patch}}", patch)
                    )
                    generated_tags.append(rendered)
                    if not resolved_version:
                        resolved_version = full_ver
                    if not pre:
                        highest_priority_latest_candidate = True
        elif tag_type == "sha":
            prefix = kv.get("prefix", "sha-")
            generated_tags.append(f"{prefix}{sha[:7]}")
        elif tag_type == "raw":
            raw_val = kv.get("value", "")
            if raw_val:
                generated_tags.append(raw_val)
        else:
            raise WorkflowExpressionError(
                f"Unsupported docker/metadata-action tag type: {tag_type!r}"
            )

    # Implicit `latest` generation per docker/metadata-action flavor semantics.
    if flavor_latest == "true" and event_name != "pull_request":
        generated_tags.append("latest")
    elif flavor_latest == "auto" and highest_priority_latest_candidate:
        generated_tags.append("latest")

    unique_tags = list(dict.fromkeys(generated_tags))
    full_refs = [f"{img}:{tag}" for img in images for tag in unique_tags]
    return {
        "tags": "\n".join(full_refs),
        "labels": "",
        "version": resolved_version,
    }


def evaluate_docker_workflow_offline(
    workflow_text: str,
    tmp_path: Path,
    *,
    event_name: str,
    ref: str,
    sha: str = "abc1234567890abcdef1234567890abcdef12345",
    base_ref: str | None = None,
    repository: str = OFFICIAL_REPO,
) -> WorkflowPublishPlan:
    """Strictly parse and offline-evaluate `.github/workflows/docker.yml` for a synthetic event."""
    wf = parse_workflow_yaml(workflow_text)
    on_block = wf.get("on")
    if not isinstance(on_block, Mapping):
        raise WorkflowParseError("Workflow missing 'on' trigger mapping")

    triggered = _matches_on_trigger(
        on_block, event_name=event_name, ref=ref, base_ref=base_ref
    )
    if not triggered:
        return WorkflowPublishPlan(
            triggered=False,
            publish_jobs_ran=[],
            pushed_image_refs=[],
            pushed_tags=set(),
            failed_jobs=[],
        )

    if ref.startswith("refs/tags/"):
        ref_type = "tag"
        ref_name = ref[len("refs/tags/") :]
    elif ref.startswith("refs/heads/"):
        ref_type = "branch"
        ref_name = ref[len("refs/heads/") :]
    else:
        ref_type = "branch"
        ref_name = ref

    owner = repository.split("/", 1)[0]
    base_ctx: dict[str, Any] = {
        "github": {
            "event_name": event_name,
            "ref": ref,
            "ref_name": ref_name,
            "ref_type": ref_type,
            "sha": sha,
            "repository": repository,
            "repository_owner": owner,
            "actor": "synthetic-actor",
            "event": {"head_commit": {"timestamp": "2026-06-01T00:00:00Z"}},
        },
        "env": {},
        "inputs": {"auto_update_compatible": False},
        "secrets": {"GITHUB_TOKEN": "synth_gh_token"},
        "needs": {},
        "steps": {},
        "__success__": True,
    }

    wf_env = wf.get("env") or {}
    if isinstance(wf_env, Mapping):
        for k, v in wf_env.items():
            base_ctx["env"][k] = str(interpolate_gha_string(v, base_ctx))

    jobs = wf.get("jobs")
    if not isinstance(jobs, Mapping):
        raise WorkflowParseError("Workflow missing 'jobs' mapping")

    # Isolated synthetic repo for running real `scripts/release_tools.py classify-ref`.
    synth_repo = tmp_path / "wf_synth_repo"
    (synth_repo / "scripts").mkdir(parents=True, exist_ok=True)
    if RELEASE_TOOLS_PATH.is_file():
        shutil.copy2(RELEASE_TOOLS_PATH, synth_repo / "scripts" / "release_tools.py")
    (synth_repo / "pyproject.toml").write_text(
        '[project]\nname = "mi-health-link"\nversion = "0.6.0"\n',
        encoding="utf-8",
    )

    # Fake docker shim for offline execution of `docker buildx imagetools create` steps.
    fake_bin_dir = tmp_path / "wf_fake_bin"
    fake_bin_dir.mkdir(parents=True, exist_ok=True)
    promoted_log = tmp_path / "wf_promoted_tags.log"
    promoted_log.write_text("", encoding="utf-8")
    fake_docker = fake_bin_dir / "docker"
    fake_docker.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        'if [ "${1:-}" = "buildx" ] && [ "${2:-}" = "imagetools" ] && [ "${3:-}" = "create" ]; then\n'
        "  shift 3\n"
        '  while [ "$#" -gt 0 ]; do\n'
        '    if [ "$1" = "--tag" ] && [ "$#" -ge 2 ]; then\n'
        '      printf "%s\\n" "$2" >> "${FAKE_PROMOTE_LOG}"\n'
        "      shift 2\n"
        "    else\n"
        "      shift 1\n"
        "    fi\n"
        "  done\n"
        "  exit 0\n"
        "fi\n"
        'if [ "${1:-}" = "buildx" ] && [ "${2:-}" = "imagetools" ] && [ "${3:-}" = "inspect" ]; then\n'
        '  TARGET_REF="${4:-}"\n'
        '  if [ -n "${TARGET_REF}" ] && grep -Fxq "${TARGET_REF}" "${FAKE_PROMOTE_LOG}" 2>/dev/null; then\n'
        '    printf "%s\\n" "${DIGEST:-}"\n'
        "    exit 0\n"
        "  fi\n"
        '  echo "manifest unknown" >&2\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    job_status: dict[str, str] = {}
    publish_jobs_ran: list[str] = []
    pushed_refs: list[str] = []
    failed_jobs: list[str] = []

    for job_id, job_def in jobs.items():
        if not isinstance(job_def, Mapping):
            continue
        raw_needs = job_def.get("needs")
        if isinstance(raw_needs, str):
            needs_list = [raw_needs]
        elif isinstance(raw_needs, list):
            needs_list = [str(n) for n in raw_needs]
        else:
            needs_list = []

        deps_ok = all(job_status.get(dep) == "success" for dep in needs_list)
        job_ctx = {
            **base_ctx,
            "steps": {},
            "__success__": deps_ok,
        }

        job_if = job_def.get("if")
        if job_if is not None:
            should_run = _gha_truthy(eval_gha_expression(str(job_if), job_ctx)) and deps_ok
        else:
            should_run = deps_ok

        if not should_run:
            job_status[job_id] = "skipped"
            continue

        job_failed = False
        job_pushed = False
        steps = job_def.get("steps") or []
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            step_if = step.get("if")
            if step_if is not None:
                if not _gha_truthy(eval_gha_expression(str(step_if), job_ctx)):
                    continue

            step_id = str(step.get("id") or "")
            uses = str(step.get("uses") or "")
            with_block = step.get("with") if isinstance(step.get("with"), Mapping) else {}
            run_script = step.get("run")

            if uses.startswith("docker/metadata-action@"):
                outputs = _evaluate_metadata_action(with_block, job_ctx)
                if step_id:
                    job_ctx["steps"][step_id] = {"outputs": outputs}
                continue

            if uses.startswith("docker/build-push-action@"):
                push_val = interpolate_gha_string(with_block.get("push", False), job_ctx)
                if _gha_truthy(push_val):
                    job_pushed = True
                    raw_tags = str(interpolate_gha_string(with_block.get("tags", ""), job_ctx))
                    for line in raw_tags.splitlines():
                        ref_item = line.strip()
                        if ref_item:
                            pushed_refs.append(ref_item)
                    if step_id:
                        job_ctx["steps"][step_id] = {"outputs": {"digest": DIGEST_B}}
                continue

            if isinstance(run_script, str) and "release_tools.py" in run_script and "classify-ref" in run_script:
                gh_out = tmp_path / f"gh_output_{job_id}_{step_id or 'plan'}.txt"
                gh_out.write_text("", encoding="utf-8")
                step_env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "GITHUB_REF": ref,
                    "GITHUB_REF_TYPE": ref_type,
                    "GITHUB_SHA": sha,
                    "GITHUB_OUTPUT": str(gh_out),
                    "REGISTRY": str(job_ctx["env"].get("REGISTRY", "ghcr.io")),
                    "IMAGE_NAME": str(job_ctx["env"].get("IMAGE_NAME", repository)),
                }
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(synth_repo / "scripts" / "release_tools.py"),
                        "classify-ref",
                        "--repo-root",
                        str(synth_repo),
                        "--ref",
                        step_env["GITHUB_REF"],
                        "--sha",
                        step_env["GITHUB_SHA"],
                        "--image",
                        f"{step_env['REGISTRY']}/{step_env['IMAGE_NAME']}",
                        "--github-output",
                        str(gh_out),
                    ],
                    cwd=str(synth_repo),
                    env=step_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode != 0:
                    job_failed = True
                    break
                parsed_out: dict[str, str] = {}
                for out_line in gh_out.read_text(encoding="utf-8").splitlines():
                    if "=" in out_line:
                        ok, ov = out_line.split("=", 1)
                        parsed_out[ok.strip()] = ov.strip()
                if step_id:
                    job_ctx["steps"][step_id] = {"outputs": parsed_out}
                continue

            if isinstance(run_script, str) and "docker buildx imagetools create" in run_script:
                step_env: dict[str, str] = {
                    "PATH": f"{fake_bin_dir}:/usr/bin:/bin",
                    "FAKE_PROMOTE_LOG": str(promoted_log),
                    "FAKE_INSPECT_NOT_FOUND": "0",
                }
                raw_step_env = step.get("env")
                if isinstance(raw_step_env, Mapping):
                    for ek, ev in raw_step_env.items():
                        val = interpolate_gha_string(ev, job_ctx)
                        step_env[str(ek)] = (
                            "true"
                            if val is True
                            else ("false" if val is False else str(val))
                        )
                before_lines = len(promoted_log.read_text(encoding="utf-8").splitlines())
                proc = subprocess.run(
                    ["/bin/sh", "-c", run_script],
                    cwd=str(synth_repo),
                    env=step_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode != 0:
                    raise AssertionError(
                        f"Offline workflow promote step failed in job {job_id!r}: {proc.stderr}"
                    )
                after_lines = promoted_log.read_text(encoding="utf-8").splitlines()
                new_refs = [ln.strip() for ln in after_lines[before_lines:] if ln.strip()]
                if new_refs:
                    job_pushed = True
                    pushed_refs.extend(new_refs)

        if job_failed:
            job_status[job_id] = "failure"
            failed_jobs.append(job_id)
            continue

        job_status[job_id] = "success"
        if job_pushed:
            publish_jobs_ran.append(job_id)

        raw_job_outputs = job_def.get("outputs")
        resolved_job_outputs: dict[str, str] = {}
        if isinstance(raw_job_outputs, Mapping):
            for ok, ov in raw_job_outputs.items():
                val = interpolate_gha_string(ov, job_ctx)
                resolved_job_outputs[str(ok)] = (
                    "true"
                    if val is True
                    else ("false" if val is False else str(val))
                )
        base_ctx["needs"][job_id] = {"outputs": resolved_job_outputs}

    tags: set[str] = set()
    for full_ref in pushed_refs:
        if ":" in full_ref.rsplit("/", 1)[-1]:
            tags.add(full_ref.rsplit(":", 1)[1])
        else:
            tags.add(full_ref)

    return WorkflowPublishPlan(
        triggered=True,
        publish_jobs_ran=publish_jobs_ran,
        pushed_image_refs=pushed_refs,
        pushed_tags=tags,
        failed_jobs=failed_jobs,
    )


def _read_real_docker_workflow() -> str:
    assert DOCKER_WORKFLOW_PATH.is_file(), (
        f"Missing real Docker workflow file at {DOCKER_WORKFLOW_PATH}"
    )
    return DOCKER_WORKFLOW_PATH.read_text(encoding="utf-8")


def test_p01_workflow_push_main_excludes_latest_allows_main_and_sha(
    tmp_path: Path,
) -> None:
    """P01: push 到 refs/heads/main -> 不含 latest，允许 main 和提交摘要标签."""
    plan = evaluate_docker_workflow_offline(
        _read_real_docker_workflow(),
        tmp_path,
        event_name="push",
        ref="refs/heads/main",
        sha="abc1234567890abcdef1234567890abcdef12345",
    )

    assert plan.triggered is True
    assert "latest" not in plan.pushed_tags, (
        f"push to main must NEVER publish :latest, got tags={sorted(plan.pushed_tags)}"
    )
    assert "main" in plan.pushed_tags
    assert any(tag.startswith("sha-abc1234") for tag in plan.pushed_tags), (
        f"Expected commit SHA tag on main push, got tags={sorted(plan.pushed_tags)}"
    )


def test_p02_workflow_dispatch_main_excludes_latest(tmp_path: Path) -> None:
    """P02: workflow_dispatch 选择 refs/heads/main -> 不含 latest."""
    plan = evaluate_docker_workflow_offline(
        _read_real_docker_workflow(),
        tmp_path,
        event_name="workflow_dispatch",
        ref="refs/heads/main",
        sha="abc1234567890abcdef1234567890abcdef12345",
    )

    assert plan.triggered is True
    assert "latest" not in plan.pushed_tags, (
        f"workflow_dispatch on main must NEVER publish :latest, got tags={sorted(plan.pushed_tags)}"
    )


def test_p03_workflow_push_stable_tag_v0_6_1_includes_0_6_1_and_latest(
    tmp_path: Path,
) -> None:
    """P03: push 到 refs/tags/v0.6.1 -> 包含 0.6.1 和 latest，防止以删除全部发布逻辑通过验收."""
    plan = evaluate_docker_workflow_offline(
        _read_real_docker_workflow(),
        tmp_path,
        event_name="push",
        ref="refs/tags/v0.6.1",
        sha="abc1234567890abcdef1234567890abcdef12345",
    )

    assert plan.triggered is True
    assert plan.publish_jobs_ran, "Stable release tag v0.6.1 must run publish jobs"
    assert "0.6.1" in plan.pushed_tags, (
        f"Expected stable tag 0.6.1 in pushed tags, got {sorted(plan.pushed_tags)}"
    )
    assert "latest" in plan.pushed_tags, (
        f"Expected stable release tag v0.6.1 to advance latest, got {sorted(plan.pushed_tags)}"
    )


def test_p04_workflow_push_prerelease_tag_v0_6_1_rc_1_excludes_latest(
    tmp_path: Path,
) -> None:
    """P04: push 到 refs/tags/v0.6.1-rc.1 -> 不含 latest."""
    plan = evaluate_docker_workflow_offline(
        _read_real_docker_workflow(),
        tmp_path,
        event_name="push",
        ref="refs/tags/v0.6.1-rc.1",
        sha="abc1234567890abcdef1234567890abcdef12345",
    )

    assert "latest" not in plan.pushed_tags, (
        f"Prerelease tag v0.6.1-rc.1 must NEVER publish :latest, got tags={sorted(plan.pushed_tags)}"
    )


def test_p05_workflow_push_invalid_tag_vbad_x_y_excludes_latest(
    tmp_path: Path,
) -> None:
    """P05: push 到 refs/tags/vbad.x.y -> 非正式版本，不含 latest."""
    plan = evaluate_docker_workflow_offline(
        _read_real_docker_workflow(),
        tmp_path,
        event_name="push",
        ref="refs/tags/vbad.x.y",
        sha="abc1234567890abcdef1234567890abcdef12345",
    )

    assert "latest" not in plan.pushed_tags, (
        f"Non-semver tag vbad.x.y must NEVER publish :latest, got tags={sorted(plan.pushed_tags)}"
    )


def test_p06_workflow_pull_request_to_main_does_not_publish(tmp_path: Path) -> None:
    """P06: pull_request 指向 main -> 发布任务不运行，无推送计划."""
    plan = evaluate_docker_workflow_offline(
        _read_real_docker_workflow(),
        tmp_path,
        event_name="pull_request",
        ref="refs/pull/42/merge",
        base_ref="main",
        sha="abc1234567890abcdef1234567890abcdef12345",
    )

    assert plan.triggered is True
    assert plan.publish_jobs_ran == [], (
        f"pull_request must never run publish jobs, got {plan.publish_jobs_ran}"
    )
    assert plan.pushed_tags == set(), (
        f"pull_request must have empty push plan, got {sorted(plan.pushed_tags)}"
    )

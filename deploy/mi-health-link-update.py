#!/usr/bin/env python3
"""Host-side Docker Compose updater for Mi Health Link (Python stdlib only).

Security & operational guarantees:
- Runs strictly on the host; app containers (`mcp`, `sync`) NEVER receive `/var/run/docker.sock`.
- Three modes: `manual`, `notify` (default), and `auto`.
- Only accepts stable GitHub Releases from official repo `alotofganlan/mi-health-link`
  with exact release asset `mi-health-link-update.json` matching tag and image digest.
- Auto-update is strictly fail-closed: only compatible semver patch releases with
  explicit `auto_update=true`, identical `schema_version`, and zero pending migrations.
- Enforces exclusive file locking (`fcntl.flock`), verified config + PostgreSQL backups
  (supporting both bundled Compose Postgres and external/BYO Postgres), targeted
  replacement of ONLY `mcp` and `sync` (never touching `postgres` or `keycloak`),
  post-update health checks, and automatic rollback to original config + image + services.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request


OFFICIAL_GITHUB_REPO = "alotofganlan/mi-health-link"
OFFICIAL_RELEASES_URL = (
    f"https://api.github.com/repos/{OFFICIAL_GITHUB_REPO}/releases"
)
OFFICIAL_RELEASES_LATEST_URL = (
    f"https://api.github.com/repos/{OFFICIAL_GITHUB_REPO}/releases/latest"
)
OFFICIAL_ASSET_URL_PREFIX = (
    f"https://github.com/{OFFICIAL_GITHUB_REPO}/releases/download/"
)
OFFICIAL_API_ASSET_URL_PREFIX = (
    f"https://api.github.com/repos/{OFFICIAL_GITHUB_REPO}/releases/assets/"
)
OFFICIAL_IMAGE_REPO = "ghcr.io/alotofganlan/mi-health-link"
OFFICIAL_MANIFEST_ASSET_NAME = "mi-health-link-update.json"
ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
TARGET_APP_SERVICES: tuple[str, ...] = ("mcp", "sync")
PROTECTED_INFRA_SERVICES: tuple[str, ...] = ("postgres", "keycloak-db", "keycloak")

VALID_MODES = frozenset({"manual", "notify", "auto"})
VALID_EXTERNAL_DB_RESTORE_MODES = frozenset({"dedicated", "shared"})
SYSTEM_PG_DATABASES = frozenset({"postgres", "template0", "template1"})
DOCKER_VOLUME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
DEFAULT_MODE = "notify"

# Ephemeral container scripts for Compose named-volume /data backup & restore.
# Executed via already-local pinned app image with `--pull never --network none --user 10001:10001`.
_VOLUME_BACKUP_PY = (
    "import io, os, pathlib, sys, tarfile\n"
    "root = pathlib.Path('/data')\n"
    "if not root.is_dir():\n"
    "    sys.stderr.write('/data directory missing in volume\\n')\n"
    "    sys.exit(1)\n"
    "with tarfile.open(fileobj=sys.stdout.buffer, mode='w|gz') as tf:\n"
    "    for item in sorted(root.rglob('*')):\n"
    "        if item.is_symlink():\n"
    "            sys.stderr.write(f'refusing symlink in /data: {item.name}\\n')\n"
    "            sys.exit(2)\n"
    "        if not item.is_file():\n"
    "            continue\n"
    "        rel = item.relative_to(root).as_posix()\n"
    "        raw = item.read_bytes()\n"
    "        info = tarfile.TarInfo(name=rel)\n"
    "        info.size = len(raw)\n"
    "        info.mode = 0o600\n"
    "        tf.addfile(info, io.BytesIO(raw))\n"
)

_VOLUME_RESTORE_PY = (
    "import hashlib, io, json, os, pathlib, sys, tarfile\n"
    "root = pathlib.Path('/data').resolve()\n"
    "raw_archive = sys.stdin.buffer.read()\n"
    "if not raw_archive:\n"
    "    sys.stderr.write('empty /data restore archive\\n')\n"
    "    sys.exit(1)\n"
    "payloads = {}\n"
    "hashes = {}\n"
    "with tarfile.open(fileobj=io.BytesIO(raw_archive), mode='r:gz') as tf:\n"
    "    for m in tf.getmembers():\n"
    "        if m.isdir():\n"
    "            continue\n"
    "        if not m.isfile():\n"
    "            sys.stderr.write(f'unsupported tar member: {m.name}\\n')\n"
    "            sys.exit(2)\n"
    "        cleaned = m.name\n"
    "        while cleaned.startswith('./'):\n"
    "            cleaned = cleaned[2:]\n"
    "        rel = pathlib.PurePosixPath(cleaned)\n"
    "        if not cleaned or rel.is_absolute() or '..' in rel.parts or '.' in rel.parts:\n"
    "            sys.stderr.write(f'unsafe tar path: {m.name}\\n')\n"
    "            sys.exit(2)\n"
    "        fh = tf.extractfile(m)\n"
    "        if fh is None:\n"
    "            sys.stderr.write(f'unreadable tar member: {m.name}\\n')\n"
    "            sys.exit(2)\n"
    "        data = fh.read()\n"
    "        key = rel.as_posix()\n"
    "        payloads[key] = data\n"
    "        hashes[key] = hashlib.sha256(data).hexdigest()\n"
    "root.mkdir(parents=True, exist_ok=True)\n"
    "try:\n"
    "    os.chmod(root, 0o700)\n"
    "except OSError:\n"
    "    pass\n"
    "for existing in sorted(root.rglob('*'), reverse=True):\n"
    "    if existing.is_file() or existing.is_symlink():\n"
    "        if existing.relative_to(root).as_posix() not in payloads:\n"
    "            existing.unlink(missing_ok=True)\n"
    "    elif existing.is_dir():\n"
    "        try:\n"
    "            existing.rmdir()\n"
    "        except OSError:\n"
    "            pass\n"
    "for rel_key, data in sorted(payloads.items()):\n"
    "    dst = (root / rel_key).resolve()\n"
    "    if root not in dst.parents:\n"
    "        sys.stderr.write(f'path escapes /data: {rel_key}\\n')\n"
    "        sys.exit(2)\n"
    "    dst.parent.mkdir(parents=True, exist_ok=True)\n"
    "    try:\n"
    "        os.chmod(dst.parent, 0o700)\n"
    "    except OSError:\n"
    "        pass\n"
    "    tmp = dst.parent / f'.{dst.name}.restore.tmp'\n"
    "    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
    "    with os.fdopen(fd, 'wb') as out:\n"
    "        out.write(data)\n"
    "        out.flush()\n"
    "        os.fsync(out.fileno())\n"
    "    os.replace(tmp, dst)\n"
    "    os.chmod(dst, 0o600)\n"
    "    if hashlib.sha256(dst.read_bytes()).hexdigest() != hashes[rel_key]:\n"
    "        sys.stderr.write(f'checksum mismatch after restore: {rel_key}\\n')\n"
    "        sys.exit(3)\n"
    "sys.stdout.write(json.dumps(hashes, sort_keys=True))\n"
)
DEFAULT_HEALTH_TIMEOUT_SECONDS = 120
DEFAULT_HEALTH_POLL_SECONDS = 3.0
DEFAULT_BACKUP_KEEP = 5
DEFAULT_HTTP_TIMEOUT_SECONDS = 20
MAX_MANIFEST_BYTES = 65536
MAX_RELEASE_JSON_BYTES = 2 * 1024 * 1024

SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
TAG_SEMVER_RE = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
PRERELEASE_SEMVER_RE = re.compile(
    r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)-[0-9A-Za-z.-]+(?:\+[0-9A-Za-z.-]+)?$"
)
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
DESTRUCTIVE_MIGRATION_ACTIONS = frozenset(
    {
        "drop_column",
        "delete_column",
        "remove_column",
        "drop_table",
        "rename_column",
        "rename_table",
        "alter_column_type",
        "change_column_type",
        "set_not_null",
        "add_not_null",
        "truncate",
        "truncate_table",
        "destructive",
    }
)
DESTRUCTIVE_MIGRATION_SQL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "drop_column",
        re.compile(
            r"\bDROP\s+COLUMN\b"
            r"|\bALTER\s+TABLE\b[^\n;]*?\bDROP\s+(?:IF\s+EXISTS\s+)?"
            r"(?!(?:CONSTRAINT|INDEX|DEFAULT|NOT\s+NULL|EXPRESSION|IDENTITY|POLICY|TRIGGER|RULE|STATISTICS)\b)"
            r"(?:\"[A-Za-z_][A-Za-z0-9_]*\"|[A-Za-z_][A-Za-z0-9_]*)",
            re.IGNORECASE,
        ),
    ),
    ("drop_table", re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE)),
    ("rename_column", re.compile(r"\bRENAME\s+COLUMN\b", re.IGNORECASE)),
    ("rename_table", re.compile(r"\bRENAME\s+TO\b", re.IGNORECASE)),
    (
        "alter_column_type",
        re.compile(r"\bALTER\s+COLUMN\b[^\n;]*\bTYPE\b", re.IGNORECASE),
    ),
    ("set_not_null", re.compile(r"\bSET\s+NOT\s+NULL\b", re.IGNORECASE)),
    ("truncate_table", re.compile(r"\bTRUNCATE\s+(?:TABLE\s+)?\w+", re.IGNORECASE)),
)
FLOATING_TAGS = frozenset(
    {"latest", "main", "master", "edge", "dev", "nightly", "canary", "stable"}
)
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^@\s/]+)(@)")
_BEARER_RE = re.compile(r"(?i)\b(bearer|token)\s+[A-Za-z0-9._~+/=-]{6,}")
_PGPASS_RE = re.compile(r"(?i)(PGPASSWORD=)([^\s'\"]+)")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_COMPOSE_IMAGE_DEFAULT_RE = re.compile(r"\$\{MI_HEALTH_IMAGE:-([^}]+)\}")


class UpdaterError(RuntimeError):
    """Base fail-closed updater error."""


class LockHeldError(UpdaterError):
    """Raised when another updater process already holds the lock."""


class PinnedVersionError(UpdaterError):
    """Raised when installed image is floating, untrusted, or unparseable."""


class ManifestValidationError(UpdaterError):
    """Raised when GitHub release or update manifest fails strict validation."""


class HttpStatusError(ManifestValidationError):
    """Raised when an HTTP request returns an unexpected status code."""

    def __init__(self, status_code: int, message: str, url: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url


class NoStableReleaseError(UpdaterError):
    """Raised when the official repository has no published stable Release yet (latest API 404)."""


class RuntimeMismatchError(UpdaterError):
    """Raised when running mcp/sync containers do not match each other or the current .env pin."""


class MigrationCheckError(UpdaterError):
    """Raised when schema_version or migration status cannot be safely verified."""


class BackupError(UpdaterError):
    """Raised when pre-update config or database backup/verification fails."""


class DeployError(UpdaterError):
    """Raised when image pull, digest verification, deploy, or healthcheck fails."""


@dataclass(frozen=True, order=True)
class SemVer:
    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    @classmethod
    def parse(cls, value: str) -> "SemVer":
        if not isinstance(value, str):
            raise ValueError("version must be a string")
        m = SEMVER_RE.fullmatch(value.strip())
        if not m:
            raise ValueError(f"invalid strict semver: {value!r}")
        return cls(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    def is_compatible_patch_upgrade_from(self, current: "SemVer") -> bool:
        return (
            self.major == current.major
            and self.minor == current.minor
            and self.patch > current.patch
        )


@dataclass(frozen=True)
class InstalledImage:
    raw_ref: str
    image: str
    version: SemVer
    digest: str | None
    local_build: bool = False
    image_id: str | None = None
    version_source: str = "pinned_image_tag"


@dataclass(frozen=True)
class ReleaseManifest:
    tag_name: str
    version: SemVer
    image: str
    digest: str
    auto_update: bool
    schema_version: int
    requires_migration: bool = False
    min_schema_version: int | None = None
    destructive_migration_reasons: tuple[str, ...] = ()
    release_url: str = ""
    published_at: str = ""

    @property
    def pinned_ref(self) -> str:
        return f"{self.image}:{self.version}@{self.digest}"


@dataclass(frozen=True)
class MigrationStatus:
    schema_version: int
    pending_migrations: tuple[str, ...]
    migration_required: bool
    source: str


@dataclass(frozen=True)
class EligibilityDecision:
    update_available: bool
    auto_eligible: bool
    manual_apply_eligible: bool
    reasons: tuple[str, ...]
    manual_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class DataTarget:
    kind: str  # "host_dir" | "docker_volume"
    host_dir: Path | None = None
    volume_name: str | None = None


@dataclass(frozen=True)
class BackupResult:
    backup_dir: Path
    env_backup_path: Path
    env_sha256: str
    compose_backup_path: Path
    db_dump_path: Path | None
    db_sha256: str | None
    db_toc_entries: int
    db_mode: str
    manifest_path: Path
    data_archive_path: Path | None = None
    data_sha256: str | None = None
    data_files: Mapping[str, str] = field(default_factory=dict)
    data_target_kind: str | None = None
    data_volume_name: str | None = None
    data_host_dir: Path | None = None


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class UpdaterConfig:
    compose_dir: Path
    compose_file: Path
    env_file: Path
    state_dir: Path
    mode: str
    allow_local_build_notify: bool
    db_mode: str
    health_timeout_seconds: int
    health_poll_seconds: float
    backup_keep: int
    mcp_port: int
    configured_schema_version: int | None
    migration_check_cmd: str | None
    image_migration_check_cmd: str | None
    db_backup_cmd: str | None
    db_verify_cmd: str | None
    ntfy_url: str | None
    ntfy_token: str | None
    github_token: str | None
    storage_backend: str
    database_url: str | None
    backup_database_url: str | None
    env_values: Mapping[str, str]
    secrets_to_redact: tuple[str, ...]
    data_dir: Path | None = None
    data_volume: str | None = None
    restore_database_url: str | None = None
    external_db_restore_mode: str | None = None
    db_restore_cmd: str | None = None


def utc_now_iso(now_ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(
        time.time() if now_ts is None else now_ts, tz=timezone.utc
    )
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    if not text:
        return ""
    sanitized = _URL_CRED_RE.sub(r"\1***\3", text)
    sanitized = _BEARER_RE.sub(r"\1 ***", sanitized)
    sanitized = _PGPASS_RE.sub(r"\1***", sanitized)
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            sanitized = sanitized.replace(secret, "***")
    return sanitized


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: Mapping[str, Any], mode: int = 0o600) -> None:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
        "utf-8"
    )
    atomic_write_bytes(path, raw, mode=mode)


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _ENV_LINE_RE.match(raw_line)
        if not m:
            continue
        key, raw_val = m.group(1), m.group(2).strip()
        if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in {"'", '"'}:
            val = raw_val[1:-1]
        else:
            # Strip inline comments only when preceded by whitespace.
            val = re.split(r"\s+#", raw_val, maxsplit=1)[0].strip()
        values[key] = val
    return values


def atomic_update_env_var(path: Path, key: str, value: str) -> None:
    if "\n" in value or "\r" in value:
        raise ValueError("environment value must not contain newlines")
    existing_mode = 0o600
    lines: list[str] = []
    if path.is_file():
        existing_mode = (path.stat().st_mode & 0o777) & ~0o022
        if existing_mode == 0:
            existing_mode = 0o600
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)

    replaced = False
    new_lines: list[str] = []
    for line in lines:
        m = _ENV_LINE_RE.match(line.rstrip("\r\n"))
        if m and m.group(1) == key:
            if not replaced:
                prefix = "export " if line.lstrip().startswith("export ") else ""
                new_lines.append(f"{prefix}{key}={value}\n")
                replaced = True
        else:
            new_lines.append(line)

    if not replaced:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] = new_lines[-1] + "\n"
        new_lines.append(f"{key}={value}\n")

    atomic_write_bytes(path, "".join(new_lines).encode("utf-8"), mode=existing_mode)


def extract_default_compose_image(compose_file: Path) -> str | None:
    if not compose_file.is_file():
        return None
    text = compose_file.read_text(encoding="utf-8")
    m = _COMPOSE_IMAGE_DEFAULT_RE.search(text)
    if m:
        return m.group(1).strip()
    return None


def parse_pinned_image(
    image_ref: str, state: Mapping[str, Any] | None = None
) -> InstalledImage:
    raw = (image_ref or "").strip()
    if not raw:
        raise PinnedVersionError(
            "MI_HEALTH_IMAGE is empty; pin to a stable release tag "
            f"(e.g. {OFFICIAL_IMAGE_REPO}:0.7.0)."
        )

    digest: str | None = None
    head = raw
    if "@" in raw:
        head, digest = raw.split("@", 1)
        if not DIGEST_RE.fullmatch(digest):
            raise PinnedVersionError(
                f"Invalid image digest in MI_HEALTH_IMAGE: {digest!r}"
            )

    if ":" in head.rsplit("/", 1)[-1]:
        repo, tag = head.rsplit(":", 1)
    else:
        repo, tag = head, ""

    if repo != OFFICIAL_IMAGE_REPO:
        raise PinnedVersionError(
            f"Refusing untrusted image repository {repo!r}; "
            f"only official {OFFICIAL_IMAGE_REPO!r} is supported."
        )

    if tag:
        if tag.lower() in FLOATING_TAGS:
            raise PinnedVersionError(
                f"Floating image tag {tag!r} is forbidden for safe updates. "
                f"Pin MI_HEALTH_IMAGE to an explicit stable version (e.g. {OFFICIAL_IMAGE_REPO}:0.7.0)."
            )
        normalized_tag = tag[1:] if tag.startswith("v") else tag
        try:
            version = SemVer.parse(normalized_tag)
        except ValueError as exc:
            raise PinnedVersionError(
                f"Image tag {tag!r} is not a pinned strict semver release (X.Y.Z)."
            ) from exc
        return InstalledImage(raw_ref=raw, image=repo, version=version, digest=digest)

    # Digest-only ref: require matching recorded state version + digest (fail-closed).
    if digest and state:
        state_ver = state.get("installed_version")
        state_digest = state.get("installed_digest")
        if isinstance(state_ver, str) and state_digest == digest:
            try:
                version = SemVer.parse(state_ver)
                return InstalledImage(
                    raw_ref=raw, image=repo, version=version, digest=digest
                )
            except ValueError:
                pass
    raise PinnedVersionError(
        "MI_HEALTH_IMAGE must include a pinned semver tag "
        f"(e.g. {OFFICIAL_IMAGE_REPO}:0.7.0 or {OFFICIAL_IMAGE_REPO}:0.7.0@sha256:...)."
    )


def _detect_destructive_migration_operations(
    manifest: Mapping[str, Any],
) -> tuple[str, ...]:
    """Detect declared or planned backward-incompatible / destructive schema operations."""
    reasons: list[str] = []

    if "backward_compatible" in manifest:
        bc = manifest["backward_compatible"]
        if type(bc) is not bool:
            raise ManifestValidationError(
                "Manifest 'backward_compatible' must be a boolean when present"
            )
        if bc is False:
            reasons.append("manifest declares backward_compatible=false")

    candidate_ops: list[Any] = []
    plan = manifest.get("migration_plan")
    if isinstance(plan, Mapping):
        for key in ("operations", "steps", "changes", "migrations", "sql"):
            val = plan.get(key)
            if isinstance(val, list):
                candidate_ops.extend(val)
            elif isinstance(val, str) and val.strip():
                candidate_ops.append(val)
        if plan.get("destructive") is True or plan.get("backward_compatible") is False:
            reasons.append("migration_plan marks backward-incompatible/destructive changes")
    elif isinstance(plan, list):
        candidate_ops.extend(plan)

    for top_key in ("migrations", "schema_changes", "operations"):
        val = manifest.get(top_key)
        if isinstance(val, list):
            candidate_ops.extend(val)

    for op in candidate_ops:
        if isinstance(op, str):
            for label, pattern in DESTRUCTIVE_MIGRATION_SQL_PATTERNS:
                if pattern.search(op):
                    reasons.append(f"destructive migration SQL ({label})")
            continue
        if not isinstance(op, Mapping):
            continue

        if op.get("destructive") is True or op.get("breaking") is True:
            reasons.append("destructive migration operation flagged")
        if op.get("backward_compatible") is False:
            reasons.append("backward-incompatible migration operation flagged")

        action_raw = str(
            op.get("action") or op.get("type") or op.get("op") or ""
        ).strip().lower()
        table = str(op.get("table") or "").strip()
        column = str(op.get("column") or "").strip()
        target_desc = (
            f"{table}.{column}" if table and column else (table or column or "schema")
        )
        if action_raw in DESTRUCTIVE_MIGRATION_ACTIONS:
            reasons.append(
                f"destructive backward-incompatible {action_raw} on {target_desc}"
            )

        for sql_key in ("sql", "statement", "query"):
            sql_text = op.get(sql_key)
            if isinstance(sql_text, str) and sql_text.strip():
                for label, pattern in DESTRUCTIVE_MIGRATION_SQL_PATTERNS:
                    if pattern.search(sql_text):
                        reasons.append(
                            f"destructive migration SQL ({label} on {target_desc})"
                        )

    return tuple(dict.fromkeys(reasons))


def parse_and_validate_manifest(
    release_payload: Mapping[str, Any],
    manifest_bytes: bytes,
) -> ReleaseManifest:
    if not isinstance(release_payload, Mapping):
        raise ManifestValidationError("GitHub release payload must be a JSON object")

    if release_payload.get("draft") is not False:
        raise ManifestValidationError("Refusing draft GitHub release")
    if release_payload.get("prerelease") is not False:
        raise ManifestValidationError("Refusing prerelease GitHub release")

    tag_name = release_payload.get("tag_name")
    if isinstance(tag_name, str) and PRERELEASE_SEMVER_RE.fullmatch(tag_name.strip()):
        raise ManifestValidationError(
            f"Refusing prerelease release tag {tag_name!r} (SemVer prerelease identifier detected)"
        )
    if not isinstance(tag_name, str) or not TAG_SEMVER_RE.fullmatch(tag_name):
        raise ManifestValidationError(
            f"Release tag_name {tag_name!r} is not a strict stable release tag (vX.Y.Z)"
        )

    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ManifestValidationError(
            f"Manifest asset exceeds {MAX_MANIFEST_BYTES} bytes limit"
        )

    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except Exception as exc:
        raise ManifestValidationError(
            f"Manifest asset is not valid UTF-8 JSON: {type(exc).__name__}"
        ) from exc

    if not isinstance(manifest, dict):
        raise ManifestValidationError("Manifest root must be a JSON object")

    required_keys = ("version", "image", "digest", "auto_update", "schema_version")
    missing = [k for k in required_keys if k not in manifest]
    if missing:
        raise ManifestValidationError(
            f"Manifest missing required field(s): {', '.join(missing)}"
        )

    raw_version = manifest["version"]
    if not isinstance(raw_version, str):
        raise ManifestValidationError("Manifest 'version' must be a string")
    if PRERELEASE_SEMVER_RE.fullmatch(raw_version.strip()):
        raise ManifestValidationError(
            f"Refusing prerelease version {raw_version!r} (SemVer prerelease identifier detected)"
        )
    try:
        version = SemVer.parse(raw_version)
    except ValueError as exc:
        raise ManifestValidationError(str(exc)) from exc

    expected_tag = f"v{version}"
    if tag_name != expected_tag:
        raise ManifestValidationError(
            f"Manifest version {version} does not match release tag {tag_name!r} "
            f"(expected {expected_tag!r})"
        )

    image = manifest["image"]
    if not isinstance(image, str) or image != OFFICIAL_IMAGE_REPO:
        raise ManifestValidationError(
            f"Manifest image {image!r} does not match official repository "
            f"{OFFICIAL_IMAGE_REPO!r}"
        )

    digest = manifest["digest"]
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise ManifestValidationError(
            "Manifest 'digest' must be a strict sha256:<64-lowercase-hex> digest"
        )

    auto_update = manifest["auto_update"]
    if type(auto_update) is not bool:
        raise ManifestValidationError("Manifest 'auto_update' must be a boolean")

    schema_version = manifest["schema_version"]
    if type(schema_version) is not int or schema_version < 1:
        raise ManifestValidationError(
            "Manifest 'schema_version' must be a positive integer"
        )

    min_schema_version: int | None = None
    if "min_schema_version" in manifest and manifest["min_schema_version"] is not None:
        raw_min_sv = manifest["min_schema_version"]
        if type(raw_min_sv) is not int or raw_min_sv < 1:
            raise ManifestValidationError(
                "Manifest 'min_schema_version' must be a positive integer when present"
            )
        min_schema_version = raw_min_sv

    requires_migration = False
    for flag_key in ("requires_migration", "migrations_required"):
        if flag_key in manifest:
            flag_val = manifest[flag_key]
            if type(flag_val) is not bool:
                raise ManifestValidationError(
                    f"Manifest '{flag_key}' must be a boolean when present"
                )
            if flag_val:
                requires_migration = True

    destructive_reasons = _detect_destructive_migration_operations(manifest)

    release_url = str(release_payload.get("html_url") or "")
    published_at = str(release_payload.get("published_at") or "")
    return ReleaseManifest(
        tag_name=tag_name,
        version=version,
        image=image,
        digest=digest,
        auto_update=auto_update,
        schema_version=schema_version,
        requires_migration=requires_migration,
        min_schema_version=min_schema_version,
        destructive_migration_reasons=destructive_reasons,
        release_url=release_url,
        published_at=published_at,
    )


def find_official_manifest_asset_url(release_payload: Mapping[str, Any]) -> str:
    if release_payload.get("draft") is not False:
        raise ManifestValidationError("Refusing draft GitHub release")
    if release_payload.get("prerelease") is not False:
        raise ManifestValidationError("Refusing prerelease GitHub release")
    tag_name = release_payload.get("tag_name")
    if isinstance(tag_name, str) and PRERELEASE_SEMVER_RE.fullmatch(tag_name.strip()):
        raise ManifestValidationError(
            f"Refusing prerelease release tag {tag_name!r} (SemVer prerelease identifier detected)"
        )
    if not isinstance(tag_name, str) or not TAG_SEMVER_RE.fullmatch(tag_name):
        raise ManifestValidationError(
            f"Release tag_name {tag_name!r} is not a strict stable release tag (vX.Y.Z)"
        )

    assets = release_payload.get("assets")
    if not isinstance(assets, list):
        raise ManifestValidationError("GitHub release payload missing assets list")

    matched = [
        asset
        for asset in assets
        if isinstance(asset, Mapping)
        and asset.get("name") == OFFICIAL_MANIFEST_ASSET_NAME
    ]
    if len(matched) != 1:
        raise ManifestValidationError(
            f"Expected exactly 1 {OFFICIAL_MANIFEST_ASSET_NAME!r} release asset, "
            f"found {len(matched)}"
        )

    asset = matched[0]
    expected_browser_url = (
        f"{OFFICIAL_ASSET_URL_PREFIX}{tag_name}/{OFFICIAL_MANIFEST_ASSET_NAME}"
    )
    browser_url = asset.get("browser_download_url")
    if isinstance(browser_url, str) and browser_url == expected_browser_url:
        return browser_url

    api_url = asset.get("url")
    if isinstance(api_url, str) and api_url.startswith(OFFICIAL_API_ASSET_URL_PREFIX):
        return api_url

    raise ManifestValidationError(
        f"Release asset URL does not belong to official repository {OFFICIAL_GITHUB_REPO!r}"
    )


def evaluate_update_eligibility(
    installed: InstalledImage,
    manifest: ReleaseManifest,
    migration_status: MigrationStatus | None,
    *,
    allow_non_patch_manual: bool = False,
) -> EligibilityDecision:
    if manifest.version == installed.version:
        return EligibilityDecision(
            update_available=False,
            auto_eligible=False,
            manual_apply_eligible=False,
            reasons=("up_to_date",),
            manual_reasons=("up_to_date",),
        )
    if manifest.version < installed.version:
        return EligibilityDecision(
            update_available=False,
            auto_eligible=False,
            manual_apply_eligible=False,
            reasons=("target_older_than_current",),
            manual_reasons=("target_older_than_current",),
        )

    auto_reasons: list[str] = []
    manual_reasons: list[str] = []

    if installed.local_build or installed.image != OFFICIAL_IMAGE_REPO:
        auto_reasons.append("local_build")
        manual_reasons.append("local_build")

    is_patch = manifest.version.is_compatible_patch_upgrade_from(installed.version)
    if not is_patch:
        auto_reasons.append("non_patch_release")
        if not allow_non_patch_manual:
            manual_reasons.append("non_patch_release")

    if manifest.auto_update is not True:
        auto_reasons.append("auto_update_disabled_in_manifest")

    if manifest.requires_migration:
        auto_reasons.append("migration_required_by_manifest")
        manual_reasons.append("migration_required_by_manifest")

    if manifest.destructive_migration_reasons:
        auto_reasons.append("backward_incompatible_migration")
        manual_reasons.append("backward_incompatible_migration")

    if migration_status is None:
        auto_reasons.append("schema_status_unavailable")
        manual_reasons.append("schema_status_unavailable")
    else:
        if (
            manifest.min_schema_version is not None
            and migration_status.schema_version < manifest.min_schema_version
        ):
            auto_reasons.append("schema_version_unsupported")
            manual_reasons.append("schema_version_unsupported")
        if migration_status.schema_version != manifest.schema_version:
            auto_reasons.append("schema_version_mismatch")
            manual_reasons.append("schema_version_mismatch")
        if migration_status.migration_required or migration_status.pending_migrations:
            auto_reasons.append("pending_migrations")
            manual_reasons.append("pending_migrations")

    return EligibilityDecision(
        update_available=True,
        auto_eligible=len(auto_reasons) == 0,
        manual_apply_eligible=len(manual_reasons) == 0,
        reasons=tuple(auto_reasons),
        manual_reasons=tuple(manual_reasons),
    )


def parse_migration_status_json(raw_stdout: str, source: str) -> MigrationStatus:
    try:
        payload = json.loads(raw_stdout)
    except Exception as exc:
        raise MigrationCheckError(
            f"Migration check ({source}) returned invalid JSON: {type(exc).__name__}"
        ) from exc

    if not isinstance(payload, dict):
        raise MigrationCheckError(f"Migration check ({source}) output must be a JSON object")

    raw_sv = payload.get("schema_version", payload.get("current_schema_version"))
    if type(raw_sv) is not int or raw_sv < 1:
        raise MigrationCheckError(
            f"Migration check ({source}) missing positive integer 'schema_version'"
        )

    raw_pending = payload.get("pending_migrations", [])
    pending_list: tuple[str, ...]
    if isinstance(raw_pending, list):
        if not all(isinstance(item, str) for item in raw_pending):
            raise MigrationCheckError(
                f"Migration check ({source}) 'pending_migrations' list must contain strings"
            )
        pending_list = tuple(raw_pending)
    elif type(raw_pending) is int and raw_pending >= 0:
        pending_list = tuple(f"pending_{idx + 1}" for idx in range(raw_pending))
    else:
        raise MigrationCheckError(
            f"Migration check ({source}) 'pending_migrations' must be a list of strings or non-negative int"
        )

    raw_req = payload.get("migration_required")
    if raw_req is None:
        migration_required = len(pending_list) > 0
    elif type(raw_req) is bool:
        migration_required = raw_req or len(pending_list) > 0
    else:
        raise MigrationCheckError(
            f"Migration check ({source}) 'migration_required' must be a boolean"
        )

    return MigrationStatus(
        schema_version=raw_sv,
        pending_migrations=pending_list,
        migration_required=migration_required,
        source=source,
    )


def parse_postgres_dsn_to_pg_env(dsn: str) -> dict[str, str]:
    """Parse a PostgreSQL URI into libpq PG* env vars so passwords never appear in argv."""
    parsed = urllib.parse.urlsplit(dsn.strip())
    if parsed.scheme not in {"postgresql", "postgres"}:
        raise BackupError("DATABASE_URL must use postgresql:// or postgres:// scheme")
    env: dict[str, str] = {}
    if parsed.hostname:
        env["PGHOST"] = parsed.hostname
    if parsed.port is not None:
        env["PGPORT"] = str(parsed.port)
    dbname = urllib.parse.unquote(parsed.path.lstrip("/"))
    if not dbname:
        raise BackupError("DATABASE_URL is missing database name")
    env["PGDATABASE"] = dbname
    if parsed.username is not None:
        env["PGUSER"] = urllib.parse.unquote(parsed.username)
    if parsed.password is not None:
        env["PGPASSWORD"] = urllib.parse.unquote(parsed.password)

    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    query_map = {
        "sslmode": "PGSSLMODE",
        "sslrootcert": "PGSSLROOTCERT",
        "sslcert": "PGSSLCERT",
        "sslkey": "PGSSLKEY",
        "connect_timeout": "PGCONNECT_TIMEOUT",
    }
    for qk, env_key in query_map.items():
        if qk in query and query[qk]:
            env[env_key] = query[qk][0]
    return env


class _StrictRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts: frozenset[str], allow_http: bool = False) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts
        self._allow_http = allow_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        allowed_schemes = {"https", "http"} if self._allow_http else {"https"}
        if parsed.scheme not in allowed_schemes:
            raise ManifestValidationError(
                f"Refusing redirect to disallowed scheme: {parsed.scheme!r}"
            )
        host = (parsed.hostname or "").lower()
        if host not in self._allowed_hosts:
            raise ManifestValidationError(
                f"Refusing redirect to untrusted host: {host!r}"
            )
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and host != "api.github.com":
            # Never forward GitHub API auth tokens to asset CDN hosts.
            for hdr in list(new_req.headers):
                if hdr.lower() == "authorization":
                    del new_req.headers[hdr]
            for hdr in list(new_req.unredirected_hdrs):
                if hdr.lower() == "authorization":
                    del new_req.unredirected_hdrs[hdr]
        return new_req


def default_http_get(
    url: str,
    headers: Mapping[str, str],
    max_bytes: int,
    timeout: int = DEFAULT_HTTP_TIMEOUT_SECONDS,
    *,
    allowed_hosts: frozenset[str] = ALLOWED_DOWNLOAD_HOSTS,
    allow_http: bool = False,
) -> bytes:
    parsed = urllib.parse.urlsplit(url)
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if parsed.scheme not in allowed_schemes:
        raise ManifestValidationError(f"Disallowed URL scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    if host not in allowed_hosts:
        raise ManifestValidationError(f"Refusing request to untrusted host: {host!r}")

    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    opener = urllib.request.build_opener(
        _StrictRedirectHandler(allowed_hosts=allowed_hosts, allow_http=allow_http)
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status != 200:
                raise HttpStatusError(
                    status, f"Unexpected HTTP status {status}", url=url
                )
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ManifestValidationError(
                    f"HTTP response exceeded maximum allowed size ({max_bytes} bytes)"
                )
            return data
    except ManifestValidationError:
        raise
    except urllib.error.HTTPError as exc:
        raise HttpStatusError(
            exc.code,
            f"GitHub HTTP error {exc.code} while fetching release metadata",
            url=url,
        ) from exc
    except Exception as exc:
        raise ManifestValidationError(
            f"HTTP fetch failed ({type(exc).__name__})"
        ) from exc


def default_http_health_check(port: int, timeout: float = 3.0) -> tuple[bool, str]:
    url = f"http://127.0.0.1:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = json.loads(resp.read(8192).decode("utf-8"))
            if resp.status == 200 and isinstance(body, dict) and body.get("status") == "ok":
                return True, "ok"
            return False, f"unexpected health response (status={resp.status})"
    except Exception as exc:
        return False, f"health probe failed ({type(exc).__name__})"


def default_send_ntfy(
    url: str,
    token: str | None,
    title: str,
    message: str,
    timeout: int = 10,
) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"https", "http"}:
        return
    headers = {
        "Title": title,
        "Content-Type": "text/plain; charset=utf-8",
        "User-Agent": "mi-health-link-updater",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        url, data=message.encode("utf-8"), headers=headers, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read(1024)


def default_run_command(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    input_bytes: bytes | None = None,
    stdout_path: Path | None = None,
    timeout: int = 300,
) -> CommandResult:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    if stdout_path is not None:
        fd = os.open(str(stdout_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "wb") as out_fh:
                proc = subprocess.run(
                    list(cmd),
                    cwd=str(cwd) if cwd else None,
                    env=merged_env,
                    input=input_bytes,
                    stdout=out_fh,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    check=False,
                )
        except subprocess.TimeoutExpired as exc:
            return CommandResult(returncode=124, stdout="", stderr=f"command timed out: {exc.timeout}s")
        return CommandResult(
            returncode=proc.returncode,
            stdout="",
            stderr=(proc.stderr or b"").decode("utf-8", errors="replace"),
        )

    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd) if cwd else None,
            env=merged_env,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(returncode=124, stdout="", stderr=f"command timed out: {exc.timeout}s")
    return CommandResult(
        returncode=proc.returncode,
        stdout=(proc.stdout or b"").decode("utf-8", errors="replace"),
        stderr=(proc.stderr or b"").decode("utf-8", errors="replace"),
    )


class UpdaterLock:
    """Non-blocking exclusive flock guarding updater mutations."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def acquire(self) -> None:
        ensure_private_dir(self.lock_path.parent)
        fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                raise LockHeldError(
                    f"Another updater instance already holds lock {self.lock_path}"
                ) from exc
            raise UpdaterError(f"Failed to acquire lock {self.lock_path}: {exc}") from exc
        os.ftruncate(fd, 0)
        os.write(fd, f"pid={os.getpid()} acquired_at={utc_now_iso()}\n".encode("utf-8"))
        os.fsync(fd)
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> "UpdaterLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def load_updater_config(
    compose_dir: Path,
    *,
    env_file: Path | None = None,
    compose_file: Path | None = None,
    state_dir: Path | None = None,
    mode_override: str | None = None,
    allow_local_build_notify_override: bool | None = None,
) -> UpdaterConfig:
    resolved_dir = compose_dir.resolve()
    resolved_compose = (compose_file or (resolved_dir / "docker-compose.yml")).resolve()
    resolved_env = (env_file or (resolved_dir / ".env")).resolve()
    env_values = parse_env_file(resolved_env)

    def get_opt(name: str, default: str = "") -> str:
        if name in env_values and env_values[name] != "":
            return env_values[name]
        env_os = os.environ.get(name, "")
        return env_os if env_os != "" else default

    raw_mode = (mode_override or get_opt("MI_HEALTH_UPDATE_MODE", DEFAULT_MODE)).strip().lower()
    if raw_mode not in VALID_MODES:
        raise UpdaterError(
            f"Invalid MI_HEALTH_UPDATE_MODE {raw_mode!r}; expected one of: manual, notify, auto"
        )

    if allow_local_build_notify_override is not None:
        allow_local_build_notify = bool(allow_local_build_notify_override)
    else:
        raw_local_notify = (
            get_opt("MI_HEALTH_UPDATE_ALLOW_LOCAL_BUILD_NOTIFY", "false").strip().lower()
        )
        if raw_local_notify in {"1", "true", "yes", "on"}:
            allow_local_build_notify = True
        elif raw_local_notify in {"0", "false", "no", "off", ""}:
            allow_local_build_notify = False
        else:
            raise UpdaterError(
                f"Invalid MI_HEALTH_UPDATE_ALLOW_LOCAL_BUILD_NOTIFY {raw_local_notify!r}; "
                "expected true or false"
            )

    raw_db_mode = get_opt("MI_HEALTH_DB_MODE", "auto").strip().lower()
    if raw_db_mode not in {"auto", "compose", "external"}:
        raise UpdaterError(
            f"Invalid MI_HEALTH_DB_MODE {raw_db_mode!r}; expected auto, compose, or external"
        )

    raw_state_dir = str(state_dir) if state_dir is not None else get_opt("MI_HEALTH_UPDATE_STATE_DIR", "")
    resolved_state_dir = (
        Path(raw_state_dir).expanduser().resolve()
        if raw_state_dir
        else (resolved_dir / ".mi-health-link-updater").resolve()
    )

    def parse_int_opt(name: str, default: int, minimum: int) -> int:
        raw = get_opt(name, "").strip()
        if not raw:
            return default
        try:
            val = int(raw)
        except ValueError as exc:
            raise UpdaterError(f"{name} must be an integer") from exc
        if val < minimum:
            raise UpdaterError(f"{name} must be >= {minimum}")
        return val

    health_timeout = parse_int_opt(
        "MI_HEALTH_UPDATE_HEALTH_TIMEOUT_SECONDS", DEFAULT_HEALTH_TIMEOUT_SECONDS, 5
    )
    backup_keep = parse_int_opt("MI_HEALTH_UPDATE_BACKUP_KEEP", DEFAULT_BACKUP_KEEP, 1)
    mcp_port = parse_int_opt("MCP_PORT", 8765, 1)
    if mcp_port > 65535:
        raise UpdaterError("MCP_PORT must be <= 65535")

    raw_sv = get_opt("MI_HEALTH_SCHEMA_VERSION", "").strip()
    configured_schema_version: int | None = None
    if raw_sv:
        try:
            configured_schema_version = int(raw_sv)
        except ValueError as exc:
            raise UpdaterError("MI_HEALTH_SCHEMA_VERSION must be a positive integer") from exc
        if configured_schema_version < 1:
            raise UpdaterError("MI_HEALTH_SCHEMA_VERSION must be >= 1")

    raw_storage = get_opt("STORAGE_BACKEND", "postgres").strip().lower() or "postgres"
    if raw_storage in {"postgresql", "pg"}:
        raw_storage = "postgres"

    database_url = get_opt("DATABASE_URL", "").strip() or None
    backup_database_url = get_opt("MI_HEALTH_BACKUP_DATABASE_URL", "").strip() or None
    restore_database_url = get_opt("MI_HEALTH_RESTORE_DATABASE_URL", "").strip() or None
    db_restore_cmd = get_opt("MI_HEALTH_DB_RESTORE_CMD", "").strip() or None

    raw_ext_restore_mode = get_opt("MI_HEALTH_EXTERNAL_DB_RESTORE_MODE", "").strip().lower()
    if raw_ext_restore_mode and raw_ext_restore_mode not in VALID_EXTERNAL_DB_RESTORE_MODES:
        raise UpdaterError(
            f"Invalid MI_HEALTH_EXTERNAL_DB_RESTORE_MODE {raw_ext_restore_mode!r}; "
            "expected 'dedicated' or 'shared'"
        )
    external_db_restore_mode = raw_ext_restore_mode or None

    raw_data_dir = get_opt("MI_HEALTH_DATA_DIR", "").strip()
    resolved_data_dir: Path | None = None
    if raw_data_dir:
        cand_data = Path(raw_data_dir).expanduser()
        if not cand_data.is_absolute():
            cand_data = resolved_dir / cand_data
        resolved_data_dir = cand_data.resolve()

    raw_data_volume = get_opt("MI_HEALTH_DATA_VOLUME", "").strip()
    if raw_data_volume and not DOCKER_VOLUME_NAME_RE.fullmatch(raw_data_volume):
        raise UpdaterError(
            f"Invalid MI_HEALTH_DATA_VOLUME {raw_data_volume!r}; expected a valid Docker volume name"
        )
    data_volume = raw_data_volume or None

    secret_keys = (
        "POSTGRES_ADMIN_PASSWORD",
        "POSTGRES_APP_PASSWORD",
        "KEYCLOAK_DB_PASSWORD",
        "KEYCLOAK_ADMIN_PASSWORD",
        "MIGRATION_DATABASE_URL",
        "DATABASE_URL",
        "MI_HEALTH_BACKUP_DATABASE_URL",
        "MI_HEALTH_RESTORE_DATABASE_URL",
        "SUPABASE_SERVICE_ROLE_KEY",
        "XIAOMI_PASS_TOKEN",
        "XIAOMI_SERVICE_TOKEN",
        "XIAOMI_AUTH_NTFY_TOKEN",
        "MI_HEALTH_UPDATE_NTFY_TOKEN",
        "MI_HEALTH_UPDATE_GITHUB_TOKEN",
        "WAKE_PROBE_TOKEN",
        "SLACK_USER_TOKEN",
        "SLACK_WEBHOOK_URL",
        "NIGHTSCOUT_TOKEN",
    )
    secret_vals: list[str] = []
    for sk in secret_keys:
        sv = get_opt(sk, "").strip()
        if sv:
            secret_vals.append(sv)
            if "://" in sv:
                p = urllib.parse.urlsplit(sv)
                if p.password:
                    secret_vals.append(urllib.parse.unquote(p.password))

    return UpdaterConfig(
        compose_dir=resolved_dir,
        compose_file=resolved_compose,
        env_file=resolved_env,
        state_dir=resolved_state_dir,
        mode=raw_mode,
        allow_local_build_notify=allow_local_build_notify,
        db_mode=raw_db_mode,
        health_timeout_seconds=health_timeout,
        health_poll_seconds=DEFAULT_HEALTH_POLL_SECONDS,
        backup_keep=backup_keep,
        mcp_port=mcp_port,
        configured_schema_version=configured_schema_version,
        migration_check_cmd=get_opt("MI_HEALTH_MIGRATION_CHECK_CMD", "").strip() or None,
        image_migration_check_cmd=get_opt(
            "MI_HEALTH_IMAGE_MIGRATION_CHECK_CMD", ""
        ).strip()
        or None,
        db_backup_cmd=get_opt("MI_HEALTH_DB_BACKUP_CMD", "").strip() or None,
        db_verify_cmd=get_opt("MI_HEALTH_DB_VERIFY_CMD", "").strip() or None,
        ntfy_url=get_opt("MI_HEALTH_UPDATE_NTFY_URL", "").strip() or None,
        ntfy_token=get_opt("MI_HEALTH_UPDATE_NTFY_TOKEN", "").strip() or None,
        github_token=get_opt("MI_HEALTH_UPDATE_GITHUB_TOKEN", "").strip() or None,
        storage_backend=raw_storage,
        database_url=database_url,
        backup_database_url=backup_database_url,
        env_values=env_values,
        secrets_to_redact=tuple(dict.fromkeys(secret_vals)),
        data_dir=resolved_data_dir,
        data_volume=data_volume,
        restore_database_url=restore_database_url,
        external_db_restore_mode=external_db_restore_mode,
        db_restore_cmd=db_restore_cmd,
    )


class ComposeUpdater:
    """Host-side Docker Compose updater with injectable I/O for deterministic testing."""

    def __init__(
        self,
        config: UpdaterConfig,
        *,
        run_cmd: Callable[..., CommandResult] = default_run_command,
        http_get: Callable[..., bytes] = default_http_get,
        http_health_check: Callable[[int, float], tuple[bool, str]] = default_http_health_check,
        send_ntfy: Callable[[str, str | None, str, str], None] = default_send_ntfy,
        which: Callable[[str], str | None] = shutil.which,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        wall_clock_fn: Callable[[], float] = time.time,
        releases_latest_url: str = OFFICIAL_RELEASES_LATEST_URL,
        releases_url: str | None = None,
    ) -> None:
        self.config = config
        self.run_cmd = run_cmd
        self.http_get = http_get
        self.http_health_check = http_health_check
        self.send_ntfy = send_ntfy
        self.which = which
        self.sleep = sleep_fn
        self.clock = clock_fn
        self.wall_clock = wall_clock_fn
        self.releases_latest_url = releases_latest_url
        if releases_url is not None:
            self.releases_url: str | None = releases_url
        elif releases_latest_url == OFFICIAL_RELEASES_LATEST_URL:
            self.releases_url = OFFICIAL_RELEASES_URL
        else:
            self.releases_url = None
        self._last_container_infos: dict[str, dict[str, Any]] = {}

    @property
    def lock_path(self) -> Path:
        return self.config.state_dir / "update.lock"

    @property
    def state_path(self) -> Path:
        return self.config.state_dir / "state.json"

    @property
    def status_path(self) -> Path:
        return self.config.state_dir / "status.json"

    @property
    def log_path(self) -> Path:
        return self.config.state_dir / "update.log"

    @property
    def backups_root(self) -> Path:
        return self.config.state_dir / "backups"

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self.config.secrets_to_redact)

    def _compose_cmd(self, *args: str) -> list[str]:
        return [
            "docker",
            "compose",
            "-f",
            str(self.config.compose_file),
            "--env-file",
            str(self.config.env_file),
            *args,
        ]

    def load_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save_state(self, state: Mapping[str, Any]) -> None:
        ensure_private_dir(self.config.state_dir)
        atomic_write_json(self.state_path, state, mode=0o600)

    def read_status(self) -> dict[str, Any]:
        if not self.status_path.is_file():
            return {}
        data = json.loads(self.status_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    def record_status_and_log(
        self,
        *,
        level: str,
        outcome: str,
        message: str,
        installed: InstalledImage | None = None,
        manifest: ReleaseManifest | None = None,
        migration_status: MigrationStatus | None = None,
        decision: EligibilityDecision | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        ensure_private_dir(self.config.state_dir)
        now_iso = utc_now_iso(self.wall_clock())
        safe_message = self._redact(message)
        status_payload: dict[str, Any] = {
            "checked_at": now_iso,
            "mode": self.config.mode,
            "outcome": outcome,
            "message": safe_message,
            "current_version": str(installed.version) if installed else None,
            "current_image": installed.raw_ref if installed else None,
            "current_image_repo": installed.image if installed else None,
            "current_image_id": installed.image_id if installed else None,
            "current_digest": installed.digest if installed else None,
            "current_version_source": installed.version_source if installed else None,
            "local_build": installed.local_build if installed else False,
            "current_schema_version": (
                migration_status.schema_version if migration_status else None
            ),
            "pending_migrations": (
                list(migration_status.pending_migrations) if migration_status else None
            ),
            "latest_version": str(manifest.version) if manifest else None,
            "latest_tag": manifest.tag_name if manifest else None,
            "latest_digest": manifest.digest if manifest else None,
            "latest_schema_version": manifest.schema_version if manifest else None,
            "latest_auto_update": manifest.auto_update if manifest else None,
            "update_available": decision.update_available if decision else None,
            "auto_eligible": decision.auto_eligible if decision else None,
            "ineligible_reasons": list(decision.reasons) if decision else [],
        }
        if extra:
            for k, v in extra.items():
                status_payload[k] = self._redact(v) if isinstance(v, str) else v

        atomic_write_json(self.status_path, status_payload, mode=0o600)

        reasons_str = ",".join(decision.reasons) if decision and decision.reasons else "none"
        log_line = (
            f"{now_iso} [{level}] mode={self.config.mode} outcome={outcome} "
            f"local_build={str(status_payload['local_build']).lower()} "
            f"current={status_payload['current_version'] or 'unknown'} "
            f"latest={status_payload['latest_version'] or 'unknown'} "
            f"auto_eligible={str(status_payload['auto_eligible']).lower()} "
            f"reasons={reasons_str} message={json.dumps(safe_message, ensure_ascii=False)}\n"
        )
        fd = os.open(str(self.log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(log_line)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        return status_payload

    def resolve_installed_image(self, *, allow_local_build: bool = False) -> InstalledImage:
        state = self.load_state()
        raw_image = (self.config.env_values.get("MI_HEALTH_IMAGE") or "").strip()
        if not raw_image:
            raw_image = extract_default_compose_image(self.config.compose_file) or ""
        try:
            return parse_pinned_image(raw_image, state=state)
        except PinnedVersionError:
            if not (allow_local_build and self.config.allow_local_build_notify):
                raise
            return self._resolve_local_build_installed_image(raw_image)

    def _resolve_local_build_installed_image(self, raw_image: str) -> InstalledImage:
        """Resolve a local-build image version strictly from running mcp/sync + OCI label.

        Only invoked for opt-in read-only notify/check detection. Never masquerades as the
        official repository and never accepts floating tags on the official repository.
        """
        raw = (raw_image or "").strip()
        if not raw:
            raise PinnedVersionError(
                "Local-build notify detection requires a non-empty MI_HEALTH_IMAGE."
            )

        head = raw.split("@", 1)[0]
        if ":" in head.rsplit("/", 1)[-1]:
            repo = head.rsplit(":", 1)[0]
        else:
            repo = head

        if not repo:
            raise PinnedVersionError(
                f"Cannot parse image repository from MI_HEALTH_IMAGE={raw!r}."
            )
        if repo == OFFICIAL_IMAGE_REPO:
            raise PinnedVersionError(
                f"Local-build notify fallback refuses unpinned/floating official image {raw!r}; "
                f"pin MI_HEALTH_IMAGE to {OFFICIAL_IMAGE_REPO}:<X.Y.Z> instead."
            )

        running_ids: dict[str, str] = {}
        running_refs: dict[str, str] = {}
        for svc in TARGET_APP_SERVICES:
            info = self._inspect_service_container(svc)
            if info is None:
                raise PinnedVersionError(
                    f"Local-build notify check requires running {svc!r} container."
                )
            state = info.get("State") or {}
            run_status = state.get("Status")
            if run_status != "running":
                raise PinnedVersionError(
                    f"Local-build notify check requires {svc!r} to be running "
                    f"(current status={run_status!r})."
                )
            img_id = str(info.get("Image") or "").strip()
            if not img_id:
                raise PinnedVersionError(
                    f"Local-build notify check: {svc!r} container metadata missing Image ID."
                )
            running_ids[svc] = img_id
            cfg = info.get("Config") or {}
            cfg_img = str(cfg.get("Image") or "").strip() if isinstance(cfg, dict) else ""
            if cfg_img:
                running_refs[svc] = cfg_img

        if len(set(running_ids.values())) != 1:
            raise PinnedVersionError(
                "Local-build notify check failed: running 'mcp' and 'sync' containers "
                "use different image IDs "
                f"(mcp={running_ids['mcp'][:19]}, sync={running_ids['sync'][:19]})."
            )

        shared_image_id = running_ids[TARGET_APP_SERVICES[0]]

        if running_refs:
            if len(set(running_refs.values())) != 1:
                raise PinnedVersionError(
                    "Local-build notify check failed: running 'mcp' and 'sync' containers "
                    "have mismatched Config.Image values."
                )
            running_ref = next(iter(running_refs.values()))
            if running_ref != raw:
                # Confirm whether MI_HEALTH_IMAGE resolves to the exact same running image ID.
                ref_insp = self.run_cmd(
                    ["docker", "image", "inspect", raw],
                    cwd=self.config.compose_dir,
                    timeout=30,
                )
                ref_matches = False
                if ref_insp.returncode == 0:
                    try:
                        ref_data = json.loads(ref_insp.stdout)
                        if (
                            isinstance(ref_data, list)
                            and ref_data
                            and isinstance(ref_data[0], dict)
                            and str(ref_data[0].get("Id") or "").strip() == shared_image_id
                        ):
                            ref_matches = True
                    except Exception:
                        ref_matches = False
                if not ref_matches:
                    raise PinnedVersionError(
                        f"Local-build notify check failed: running containers ({running_ref!r}) "
                        f"do not match MI_HEALTH_IMAGE ({raw!r})."
                    )

        img_insp = self.run_cmd(
            ["docker", "image", "inspect", shared_image_id],
            cwd=self.config.compose_dir,
            timeout=30,
        )
        if img_insp.returncode != 0:
            raise PinnedVersionError(
                f"Local-build notify check failed: unable to inspect running image "
                f"{shared_image_id[:19]}: {self._redact(img_insp.stderr.strip())}"
            )
        try:
            img_data = json.loads(img_insp.stdout)
        except Exception as exc:
            raise PinnedVersionError(
                f"Local-build notify check failed: invalid docker image inspect JSON ({type(exc).__name__})"
            ) from exc
        if not isinstance(img_data, list) or not img_data or not isinstance(img_data[0], dict):
            raise PinnedVersionError(
                "Local-build notify check failed: unexpected docker image inspect output"
            )

        img_obj = img_data[0]
        inspected_id = str(img_obj.get("Id") or "").strip()
        if inspected_id and inspected_id != shared_image_id:
            raise PinnedVersionError(
                "Local-build notify check failed: inspected image ID mismatch"
            )

        labels = ((img_obj.get("Config") or {}).get("Labels") or {})
        raw_oci_version = (
            str(labels.get("org.opencontainers.image.version") or "").strip()
            if isinstance(labels, dict)
            else ""
        )
        if not raw_oci_version:
            raise PinnedVersionError(
                f"Local-build notify check failed: running image {raw!r} "
                "is missing OCI label 'org.opencontainers.image.version'."
            )
        try:
            version = SemVer.parse(raw_oci_version)
        except ValueError as exc:
            raise PinnedVersionError(
                f"Local-build notify check failed: OCI label 'org.opencontainers.image.version' "
                f"({raw_oci_version!r}) is not a strict semver release (X.Y.Z)."
            ) from exc

        return InstalledImage(
            raw_ref=raw,
            image=repo,
            version=version,
            digest=None,
            local_build=True,
            image_id=shared_image_id,
            version_source="running_container_oci_version",
        )

    def _github_api_headers(self) -> dict[str, str]:
        api_headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "mi-health-link-updater",
        }
        if self.config.github_token:
            api_headers["Authorization"] = f"Bearer {self.config.github_token}"
        return api_headers

    def _fetch_manifest_for_release_payload(
        self, release_payload: Mapping[str, Any]
    ) -> ReleaseManifest:
        asset_url = find_official_manifest_asset_url(release_payload)
        asset_headers = {"User-Agent": "mi-health-link-updater"}
        if asset_url.startswith(OFFICIAL_API_ASSET_URL_PREFIX):
            asset_headers["Accept"] = "application/octet-stream"
            if self.config.github_token:
                asset_headers["Authorization"] = f"Bearer {self.config.github_token}"

        manifest_bytes = self.http_get(asset_url, asset_headers, MAX_MANIFEST_BYTES)
        return parse_and_validate_manifest(release_payload, manifest_bytes)

    def fetch_latest_manifest(self) -> ReleaseManifest:
        api_headers = self._github_api_headers()
        try:
            raw_release = self.http_get(
                self.releases_latest_url,
                api_headers,
                MAX_RELEASE_JSON_BYTES,
            )
        except HttpStatusError as exc:
            if exc.status_code == 404:
                raise NoStableReleaseError(
                    f"No published stable GitHub Release is available yet for official "
                    f"repository {OFFICIAL_GITHUB_REPO!r}."
                ) from exc
            raise
        try:
            release_payload = json.loads(raw_release.decode("utf-8"))
        except Exception as exc:
            raise ManifestValidationError(
                f"GitHub release response is not valid JSON: {type(exc).__name__}"
            ) from exc

        return self._fetch_manifest_for_release_payload(release_payload)

    def fetch_release_manifests(
        self,
        *,
        installed_version: SemVer | None = None,
    ) -> list[ReleaseManifest]:
        """Fetch all valid stable official release manifests sorted highest SemVer first.

        Queries `/releases` so auto mode can filter candidates and select the highest
        compatible stable SemVer version; gracefully falls back to `/releases/latest`
        when a caller or stub only serves the single-release endpoint.

        Distinguishes ignorable entries (draft, prerelease, non-strict-SemVer tags, or
        historical versions <= installed_version) from manifest/asset validation errors
        on newer formal stable tags (vX.Y.Z > installed_version): if no valid candidate
        newer than installed_version exists, a newer stable release's validation error is
        explicitly surfaced instead of silently falling back to an older version.
        """
        if self.releases_url:
            api_headers = self._github_api_headers()
            try:
                raw_list = self.http_get(
                    self.releases_url,
                    api_headers,
                    MAX_RELEASE_JSON_BYTES,
                )
            except HttpStatusError as exc:
                if exc.status_code != 404:
                    raise
                raw_list = None
            if raw_list is not None:
                try:
                    parsed_list = json.loads(raw_list.decode("utf-8"))
                except Exception as exc:
                    raise ManifestValidationError(
                        f"GitHub releases response is not valid JSON: {type(exc).__name__}"
                    ) from exc
                if isinstance(parsed_list, list):
                    if not parsed_list:
                        raise NoStableReleaseError(
                            f"No published stable GitHub Release is available yet for official "
                            f"repository {OFFICIAL_GITHUB_REPO!r}."
                        )
                    valid_by_version: dict[SemVer, ReleaseManifest] = {}
                    first_error: Exception | None = None
                    newer_stable_errors: list[tuple[SemVer, Exception]] = []
                    for item in parsed_list:
                        if not isinstance(item, Mapping):
                            if first_error is None:
                                first_error = ManifestValidationError(
                                    "GitHub release list entry must be a JSON object"
                                )
                            continue
                        formal_stable_ver: SemVer | None = None
                        if (
                            item.get("draft") is False
                            and item.get("prerelease") is False
                            and isinstance(item.get("tag_name"), str)
                            and TAG_SEMVER_RE.fullmatch(item["tag_name"])
                        ):
                            try:
                                formal_stable_ver = SemVer.parse(item["tag_name"][1:])
                            except ValueError:
                                formal_stable_ver = None
                        try:
                            manifest = self._fetch_manifest_for_release_payload(item)
                        except (ManifestValidationError, HttpStatusError) as exc:
                            if first_error is None:
                                first_error = exc
                            if (
                                formal_stable_ver is not None
                                and installed_version is not None
                                and formal_stable_ver > installed_version
                            ):
                                newer_stable_errors.append((formal_stable_ver, exc))
                            continue
                        if manifest.version not in valid_by_version:
                            valid_by_version[manifest.version] = manifest
                    if valid_by_version:
                        sorted_manifests = sorted(
                            valid_by_version.values(),
                            key=lambda m: m.version,
                            reverse=True,
                        )
                        if (
                            installed_version is not None
                            and newer_stable_errors
                            and not any(m.version > installed_version for m in sorted_manifests)
                        ):
                            _, highest_err = max(
                                newer_stable_errors, key=lambda pair: pair[0]
                            )
                            raise highest_err
                        return sorted_manifests
                    if newer_stable_errors:
                        _, highest_err = max(
                            newer_stable_errors, key=lambda pair: pair[0]
                        )
                        raise highest_err
                    if first_error is not None:
                        raise first_error
                    raise NoStableReleaseError(
                        f"No eligible stable GitHub Release found for official "
                        f"repository {OFFICIAL_GITHUB_REPO!r}."
                    )
        return [self.fetch_latest_manifest()]

    def resolve_db_mode(self) -> str:
        if self.config.storage_backend == "supabase" and not self.config.database_url:
            return "supabase"
        if self.config.db_mode in {"compose", "external"}:
            return self.config.db_mode

        if self.config.backup_database_url:
            return "external"
        if self.config.database_url:
            parsed = urllib.parse.urlsplit(self.config.database_url)
            host = (parsed.hostname or "").lower()
            if host and host != "postgres":
                return "external"

        ps_res = self.run_cmd(
            self._compose_cmd("ps", "-q", "postgres"),
            cwd=self.config.compose_dir,
            timeout=30,
        )
        if ps_res.returncode == 0 and ps_res.stdout.strip():
            return "compose"
        if self.config.database_url:
            return "external"
        raise BackupError(
            "Unable to determine PostgreSQL deployment mode: no running bundled "
            "'postgres' service and no DATABASE_URL configured."
        )

    def _effective_external_dsn(self) -> str:
        dsn = self.config.backup_database_url or self.config.database_url
        if not dsn:
            raise BackupError(
                "External PostgreSQL mode requires DATABASE_URL or MI_HEALTH_BACKUP_DATABASE_URL"
            )
        return dsn

    def check_migration_status(self) -> MigrationStatus:
        # Priority 1: explicit migration checker script/command interface.
        if self.config.migration_check_cmd:
            cmd = shlex.split(self.config.migration_check_cmd)
            if not cmd:
                raise MigrationCheckError("MI_HEALTH_MIGRATION_CHECK_CMD is empty")
            env: dict[str, str] = {}
            if self.config.database_url:
                env["DATABASE_URL"] = self.config.database_url
            if self.config.backup_database_url:
                env["MI_HEALTH_BACKUP_DATABASE_URL"] = self.config.backup_database_url
            if self.config.configured_schema_version is not None:
                env["MI_HEALTH_SCHEMA_VERSION"] = str(self.config.configured_schema_version)
            res = self.run_cmd(cmd, cwd=self.config.compose_dir, env=env, timeout=60)
            if res.returncode != 0:
                raise MigrationCheckError(
                    f"Migration check command exited with status {res.returncode}: "
                    f"{self._redact(res.stderr.strip())}"
                )
            return parse_migration_status_json(res.stdout, source="migration_check_cmd")

        # Priority 2: built-in read-only PostgreSQL schema inspection.
        db_mode = self.resolve_db_mode()
        if db_mode == "supabase":
            if self.config.configured_schema_version is None:
                raise MigrationCheckError(
                    "MI_HEALTH_SCHEMA_VERSION must be explicitly set for non-PostgreSQL backends"
                )
            return MigrationStatus(
                schema_version=self.config.configured_schema_version,
                pending_migrations=(),
                migration_required=False,
                source="configured_schema_version",
            )

        sql_probe = (
            "SELECT "
            "CASE WHEN to_regclass('public.mi_health_schema_meta') IS NOT NULL THEN 'meta' "
            "WHEN to_regclass('public.schema_migrations') IS NOT NULL THEN 'schema_migrations' "
            "WHEN to_regclass('public.health_records') IS NOT NULL THEN 'bootstrap_only' "
            "ELSE 'uninitialized' END;"
        )
        probe_res = self._run_psql_query(db_mode, sql_probe)
        table_kind = probe_res.strip().splitlines()[-1].strip() if probe_res.strip() else ""

        if table_kind == "meta":
            meta_sql = (
                "SELECT COALESCE(MAX(schema_version), 0) "
                "FROM public.mi_health_schema_meta;"
            )
            raw = self._run_psql_query(db_mode, meta_sql).strip()
            try:
                sv = int(raw)
            except ValueError as exc:
                raise MigrationCheckError(
                    f"Invalid schema_version in public.mi_health_schema_meta: {raw!r}"
                ) from exc
            if sv < 1:
                raise MigrationCheckError(
                    "public.mi_health_schema_meta has no valid schema_version >= 1"
                )
            return MigrationStatus(
                schema_version=sv,
                pending_migrations=(),
                migration_required=False,
                source="postgres:mi_health_schema_meta",
            )

        if table_kind == "schema_migrations":
            col_sql = (
                "SELECT string_agg(column_name, ',') "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'schema_migrations';"
            )
            cols = {
                c.strip()
                for c in self._run_psql_query(db_mode, col_sql).strip().split(",")
                if c.strip()
            }
            if "schema_version" in cols:
                sv_col = "schema_version"
            elif "version" in cols:
                sv_col = "version"
            else:
                raise MigrationCheckError(
                    "public.schema_migrations lacks 'schema_version' or 'version' column; "
                    "configure MI_HEALTH_MIGRATION_CHECK_CMD."
                )

            pending_count = 0
            if "applied" in cols:
                p_raw = self._run_psql_query(
                    db_mode,
                    "SELECT COUNT(*) FROM public.schema_migrations WHERE applied IS DISTINCT FROM TRUE;",
                ).strip()
                pending_count = int(p_raw or "0")

            sv_raw = self._run_psql_query(
                db_mode,
                f"SELECT COALESCE(MAX({sv_col})::text, '') FROM public.schema_migrations;",
            ).strip()
            if not sv_raw or not sv_raw.isdigit() or int(sv_raw) < 1:
                raise MigrationCheckError(
                    f"Cannot parse integer schema_version from public.schema_migrations.{sv_col}: {sv_raw!r}"
                )
            pending = tuple(f"unapplied_{i + 1}" for i in range(pending_count))
            return MigrationStatus(
                schema_version=int(sv_raw),
                pending_migrations=pending,
                migration_required=pending_count > 0,
                source=f"postgres:schema_migrations.{sv_col}",
            )

        if table_kind == "bootstrap_only":
            state = self.load_state()
            sv = self.config.configured_schema_version
            if sv is None and type(state.get("schema_version")) is int:
                sv = state["schema_version"]
            if sv is None or sv < 1:
                raise MigrationCheckError(
                    "Database has bootstrap schema without migration metadata table; "
                    "set MI_HEALTH_SCHEMA_VERSION=1 in .env or configure MI_HEALTH_MIGRATION_CHECK_CMD."
                )
            return MigrationStatus(
                schema_version=sv,
                pending_migrations=(),
                migration_required=False,
                source="postgres:bootstrap_pinned",
            )

        raise MigrationCheckError(
            f"Database schema appears uninitialized or unreadable (probe={table_kind!r})"
        )

    def _run_psql_query(self, db_mode: str, sql: str) -> str:
        if db_mode == "compose":
            res = self.run_cmd(
                self._compose_cmd(
                    "exec",
                    "-T",
                    "postgres",
                    "sh",
                    "-c",
                    'PGPASSWORD="${POSTGRES_PASSWORD:-}" psql -v ON_ERROR_STOP=1 -At -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-mi_health_link}" -c "$1"',
                    "--",
                    sql,
                ),
                cwd=self.config.compose_dir,
                timeout=30,
            )
        else:
            psql_bin = self.which("psql")
            if not psql_bin:
                raise MigrationCheckError(
                    "External PostgreSQL schema check requires host 'psql' or MI_HEALTH_MIGRATION_CHECK_CMD"
                )
            pg_env = parse_postgres_dsn_to_pg_env(self._effective_external_dsn())
            res = self.run_cmd(
                [psql_bin, "-v", "ON_ERROR_STOP=1", "-At", "-c", sql],
                cwd=self.config.compose_dir,
                env=pg_env,
                timeout=30,
            )

        if res.returncode != 0:
            raise MigrationCheckError(
                f"PostgreSQL schema query failed (exit={res.returncode}): "
                f"{self._redact(res.stderr.strip())}"
            )
        return res.stdout

    def _validate_host_data_dir(
        self,
        data_dir: Path,
        *,
        must_exist: bool = True,
        compose_dir: Path | None = None,
    ) -> Path:
        """Ensure host /data bind directory never overlaps the project or updater state directory."""
        resolved_data = data_dir.resolve()
        resolved_compose = (compose_dir or self.config.compose_dir).resolve()
        resolved_state = self.config.state_dir.resolve()

        if (
            resolved_data == resolved_compose
            or resolved_compose in resolved_data.parents
            or resolved_data in resolved_compose.parents
        ):
            raise BackupError(
                f"Refusing /data path {resolved_data} that overlaps or resides inside "
                f"project compose directory {resolved_compose}; use the Compose named volume "
                "(mi_health_data:/data) or set MI_HEALTH_DATA_DIR outside the project directory."
            )

        if (
            resolved_data == resolved_state
            or resolved_state in resolved_data.parents
            or resolved_data in resolved_state.parents
        ):
            raise BackupError(
                f"Refusing /data path {resolved_data} that overlaps updater state directory "
                f"{resolved_state}."
            )

        for marker in (".git", "docker-compose.yml", ".env"):
            if (resolved_data / marker).exists():
                raise BackupError(
                    f"Refusing /data path {resolved_data}: contains project marker {marker!r}."
                )

        if must_exist and not resolved_data.is_dir():
            raise BackupError(
                f"Configured /data directory does not exist: {resolved_data}"
            )
        return resolved_data

    def _resolve_compose_config_data_target(self) -> DataTarget | None:
        """Resolve `/data` mount for mcp & sync from rendered `docker compose config --format json`."""
        if not self.config.compose_file.is_file():
            return None
        res = self.run_cmd(
            self._compose_cmd("config", "--format", "json"),
            cwd=self.config.compose_dir,
            timeout=30,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        try:
            cfg = json.loads(res.stdout)
        except Exception:
            return None
        if not isinstance(cfg, Mapping):
            return None
        services = cfg.get("services")
        top_volumes = cfg.get("volumes") if isinstance(cfg.get("volumes"), Mapping) else {}
        if not isinstance(services, Mapping):
            return None

        resolved_per_svc: dict[str, DataTarget] = {}
        for svc in TARGET_APP_SERVICES:
            svc_def = services.get(svc)
            if not isinstance(svc_def, Mapping):
                continue
            vols = svc_def.get("volumes")
            if not isinstance(vols, list):
                continue
            for vol in vols:
                if not isinstance(vol, Mapping):
                    continue
                if str(vol.get("target") or "").rstrip("/") != "/data":
                    continue
                vtype = str(vol.get("type") or "").strip().lower()
                source = str(vol.get("source") or "").strip()
                if vtype == "volume" and source:
                    vol_meta = top_volumes.get(source)
                    actual_name = (
                        str(vol_meta.get("name") or "").strip()
                        if isinstance(vol_meta, Mapping)
                        else ""
                    )
                    if not actual_name:
                        project_name = str(cfg.get("name") or "").strip()
                        actual_name = f"{project_name}_{source}" if project_name else source
                    if not DOCKER_VOLUME_NAME_RE.fullmatch(actual_name):
                        raise BackupError(
                            f"Invalid Compose /data volume name {actual_name!r} for service {svc!r}"
                        )
                    resolved_per_svc[svc] = DataTarget(
                        kind="docker_volume", volume_name=actual_name
                    )
                elif vtype == "bind" and source:
                    validated = self._validate_host_data_dir(Path(source), must_exist=True)
                    resolved_per_svc[svc] = DataTarget(kind="host_dir", host_dir=validated)
                else:
                    raise BackupError(
                        f"Unsupported /data mount type {vtype!r} in Compose config for service {svc!r}"
                    )

        if len(resolved_per_svc) != len(TARGET_APP_SERVICES):
            return None
        targets = set(resolved_per_svc.values())
        if len(targets) != 1:
            raise BackupError(
                "Compose config mounts different /data targets for 'mcp' and 'sync'; refusing upgrade."
            )
        return next(iter(targets))

    def resolve_data_target(
        self,
        container_infos: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> DataTarget:
        """Resolve and validate the `/data` backing store (named volume or isolated host dir)."""
        validated_cfg_data_dir: Path | None = None
        if self.config.data_dir is not None:
            validated_cfg_data_dir = self._validate_host_data_dir(
                self.config.data_dir, must_exist=True
            )

        infos = container_infos if container_infos is not None else self._last_container_infos
        mount_targets: dict[str, DataTarget] = {}
        containers_with_mounts = 0

        for svc in TARGET_APP_SERVICES:
            info = infos.get(svc)
            if not isinstance(info, Mapping):
                continue
            mounts = info.get("Mounts")
            if not isinstance(mounts, list):
                continue
            containers_with_mounts += 1
            for mnt in mounts:
                if not isinstance(mnt, Mapping):
                    continue
                if str(mnt.get("Destination") or "").rstrip("/") != "/data":
                    continue
                mtype = str(mnt.get("Type") or "").strip().lower()
                if mtype == "volume":
                    vol_name = str(mnt.get("Name") or "").strip()
                    if not vol_name or not DOCKER_VOLUME_NAME_RE.fullmatch(vol_name):
                        raise BackupError(
                            f"Running service {svc!r} has invalid /data volume name {vol_name!r}"
                        )
                    mount_targets[svc] = DataTarget(
                        kind="docker_volume", volume_name=vol_name
                    )
                elif mtype == "bind":
                    src = str(mnt.get("Source") or "").strip()
                    if not src:
                        raise BackupError(
                            f"Running service {svc!r} /data bind mount has empty Source"
                        )
                    validated = self._validate_host_data_dir(Path(src), must_exist=True)
                    mount_targets[svc] = DataTarget(kind="host_dir", host_dir=validated)
                else:
                    raise BackupError(
                        f"Running service {svc!r} uses unsupported /data mount type {mtype!r}; "
                        "cannot guarantee /data backup and recovery."
                    )

        if containers_with_mounts > 0:
            if len(mount_targets) != len(TARGET_APP_SERVICES):
                raise BackupError(
                    "Running 'mcp' and 'sync' containers do not both mount /data; "
                    "blocking upgrade due to missing /data recovery precondition."
                )
            if len(set(mount_targets.values())) != 1:
                raise BackupError(
                    "Running 'mcp' and 'sync' containers mount different /data targets; "
                    "blocking upgrade to prevent inconsistent /data backup/rollback."
                )
            live_target = next(iter(mount_targets.values()))
            if validated_cfg_data_dir is not None:
                if live_target.kind != "host_dir" or live_target.host_dir != validated_cfg_data_dir:
                    raise BackupError(
                        f"Configured MI_HEALTH_DATA_DIR ({validated_cfg_data_dir}) does not match "
                        f"running container /data mount ({live_target}); blocking upgrade."
                    )
            if self.config.data_volume is not None:
                if (
                    live_target.kind != "docker_volume"
                    or live_target.volume_name != self.config.data_volume
                ):
                    raise BackupError(
                        f"Configured MI_HEALTH_DATA_VOLUME ({self.config.data_volume}) does not match "
                        f"running container /data mount ({live_target}); blocking upgrade."
                    )
            return live_target

        if validated_cfg_data_dir is not None:
            return DataTarget(kind="host_dir", host_dir=validated_cfg_data_dir)

        if self.config.data_volume is not None:
            return DataTarget(kind="docker_volume", volume_name=self.config.data_volume)

        compose_target = self._resolve_compose_config_data_target()
        if compose_target is not None:
            return compose_target

        raise BackupError(
            "Blocking upgrade: /data recovery target is unknown (neither running container "
            "/data mount, MI_HEALTH_DATA_VOLUME, Compose named volume, nor isolated "
            "MI_HEALTH_DATA_DIR outside the project directory could be verified)."
        )

    def _validate_external_restore_dsn(self, dsn: str) -> dict[str, str]:
        pg_env = parse_postgres_dsn_to_pg_env(dsn)
        target_db = pg_env.get("PGDATABASE", "").strip().lower()
        if not target_db or target_db in SYSTEM_PG_DATABASES:
            raise BackupError(
                f"Refusing external PostgreSQL restore targeting system/empty database {target_db!r}"
            )
        if self.config.database_url:
            app_env = parse_postgres_dsn_to_pg_env(self.config.database_url)
            app_db = app_env.get("PGDATABASE", "").strip().lower()
            if app_db and app_db != target_db:
                raise BackupError(
                    f"MI_HEALTH_RESTORE_DATABASE_URL database ({target_db!r}) does not match "
                    f"DATABASE_URL database ({app_db!r}); refusing upgrade to prevent overwriting wrong DB."
                )
        return pg_env

    def verify_recovery_preconditions(
        self,
        installed: InstalledImage,
        container_infos: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> tuple[str, DataTarget]:
        """Fail-closed preflight ensuring both DB and /data can be safely backed up and restored."""
        db_mode = self.resolve_db_mode()

        if db_mode == "supabase":
            if not (self.config.db_backup_cmd and self.config.db_restore_cmd):
                raise BackupError(
                    "Blocking upgrade: Supabase backend lacks verifiable automated backup and "
                    "restore commands (MI_HEALTH_DB_BACKUP_CMD and MI_HEALTH_DB_RESTORE_CMD)."
                )
        elif db_mode == "compose":
            ps_res = self.run_cmd(
                self._compose_cmd("ps", "-q", "postgres"),
                cwd=self.config.compose_dir,
                timeout=30,
            )
            if ps_res.returncode != 0 or not ps_res.stdout.strip():
                raise BackupError(
                    "Blocking upgrade: bundled Compose 'postgres' container is not running; "
                    "cannot guarantee pre-update backup or atomic rollback."
                )
            if self.config.db_backup_cmd and not self.config.db_restore_cmd:
                raise BackupError(
                    "Blocking upgrade: custom MI_HEALTH_DB_BACKUP_CMD configured without "
                    "MI_HEALTH_DB_RESTORE_CMD; cannot guarantee rollback restore."
                )
        elif db_mode == "external":
            ext_mode = self.config.external_db_restore_mode
            if ext_mode is None:
                raise BackupError(
                    "Blocking upgrade: external PostgreSQL recovery policy is unknown. "
                    "To protect external shared databases from destructive rollback overwrite, "
                    "explicitly set MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=dedicated with a dedicated "
                    "owner DSN in MI_HEALTH_RESTORE_DATABASE_URL, or set "
                    "MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=shared and perform upgrades manually."
                )
            if ext_mode == "shared":
                raise BackupError(
                    "Blocking upgrade: external PostgreSQL is marked "
                    "MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=shared; refusing managed upgrade "
                    "because automatic rollback must never overwrite a shared external database."
                )
            if not self.config.restore_database_url:
                raise BackupError(
                    "Blocking upgrade: MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=dedicated requires "
                    "explicit MI_HEALTH_RESTORE_DATABASE_URL (table-owner/admin DSN) for atomic "
                    "ACL-preserving rollback."
                )
            self._validate_external_restore_dsn(self.config.restore_database_url)
            if not self.config.db_backup_cmd and not self.which("pg_dump"):
                raise BackupError(
                    "Blocking upgrade: external PostgreSQL backup requires host 'pg_dump'."
                )
            if not self.config.db_restore_cmd and not self.which("pg_restore"):
                raise BackupError(
                    "Blocking upgrade: external PostgreSQL restore requires host 'pg_restore'."
                )

        data_target = self.resolve_data_target(container_infos)
        if data_target.kind == "docker_volume" and not installed.raw_ref:
            raise BackupError(
                "Blocking upgrade: missing local pinned helper image for Compose named volume /data backup."
            )
        return db_mode, data_target

    def create_and_verify_backup(
        self,
        from_label: str,
        to_label: str,
        *,
        data_target: DataTarget | None = None,
        helper_image_ref: str | None = None,
    ) -> BackupResult:
        backup_dir: Path | None = None
        try:
            ensure_private_dir(self.backups_root)
            ts = datetime.fromtimestamp(self.wall_clock(), tz=timezone.utc).strftime(
                "%Y%m%dT%H%M%SZ"
            )
            suffix = secrets.token_hex(3)
            safe_from = re.sub(r"[^A-Za-z0-9._-]", "_", from_label)
            safe_to = re.sub(r"[^A-Za-z0-9._-]", "_", to_label)
            backup_dir = self.backups_root / f"{ts}-{safe_from}-to-{safe_to}-{suffix}"
            backup_dir.mkdir(mode=0o700, exist_ok=False)
            os.chmod(backup_dir, 0o700)

            # 1. Backup and verify configuration files.
            required_files = [
                (".env", self.config.env_file),
                ("docker-compose.yml", self.config.compose_file),
            ]
            optional_files = [
                (
                    "docker-compose.override.yml",
                    self.config.compose_dir / "docker-compose.override.yml",
                ),
                ("state.json", self.state_path),
            ]
            file_records: dict[str, dict[str, Any]] = {}

            for rel_name, src in required_files:
                if not src.is_file():
                    raise BackupError(f"Required configuration file missing: {src}")
                dst = backup_dir / rel_name
                self._copy_and_verify_file(src, dst)
                file_records[rel_name] = {
                    "size": dst.stat().st_size,
                    "sha256": sha256_file(dst),
                }

            for rel_name, src in optional_files:
                if src.is_file():
                    dst = backup_dir / rel_name
                    self._copy_and_verify_file(src, dst)
                    file_records[rel_name] = {
                        "size": dst.stat().st_size,
                        "sha256": sha256_file(dst),
                    }

            # 2. Backup and verify database.
            db_mode = self.resolve_db_mode()
            db_dump_path: Path | None = None
            db_sha256: str | None = None
            db_toc_entries = 0

            if db_mode == "supabase":
                if self.config.db_backup_cmd:
                    db_dump_path = backup_dir / "db.dump"
                    self._run_custom_db_backup(db_dump_path)
                    if self.config.db_verify_cmd:
                        db_toc_entries = self._verify_db_backup(
                            db_dump_path, db_mode, custom=True
                        )
                    else:
                        db_toc_entries = 1
                    db_sha256 = sha256_file(db_dump_path)
                    file_records["db.dump"] = {
                        "size": db_dump_path.stat().st_size,
                        "sha256": db_sha256,
                        "toc_entries": db_toc_entries,
                    }
            else:
                db_dump_path = backup_dir / "db.dump"
                if self.config.db_backup_cmd:
                    self._run_custom_db_backup(db_dump_path)
                    db_toc_entries = self._verify_db_backup(
                        db_dump_path, db_mode, custom=True
                    )
                else:
                    self._run_pg_dump(db_dump_path, db_mode)
                    db_toc_entries = self._verify_db_backup(
                        db_dump_path, db_mode, custom=False
                    )
                db_sha256 = sha256_file(db_dump_path)
                file_records["db.dump"] = {
                    "size": db_dump_path.stat().st_size,
                    "sha256": db_sha256,
                    "toc_entries": db_toc_entries,
                }

            # 3. Backup and verify /data (isolated host dir OR Compose named volume).
            resolved_data_target = data_target or self.resolve_data_target()
            data_archive_path: Path | None = None
            data_sha256: str | None = None
            data_files: dict[str, str] = {}
            data_host_dir: Path | None = None
            if resolved_data_target.kind == "host_dir":
                assert resolved_data_target.host_dir is not None
                data_host_dir = resolved_data_target.host_dir
                data_archive_path, data_sha256, data_files = (
                    self._backup_and_verify_data_dir(
                        resolved_data_target.host_dir, backup_dir
                    )
                )
            elif resolved_data_target.kind == "docker_volume":
                assert resolved_data_target.volume_name is not None
                eff_helper = helper_image_ref or (
                    self.config.env_values.get("MI_HEALTH_IMAGE") or ""
                ).strip()
                if not eff_helper:
                    raise BackupError(
                        "Incomplete backup: missing local helper image reference for "
                        f"/data volume {resolved_data_target.volume_name!r}"
                    )
                data_archive_path, data_sha256, data_files = (
                    self._backup_and_verify_docker_volume(
                        resolved_data_target.volume_name,
                        backup_dir,
                        helper_image_ref=eff_helper,
                    )
                )
            else:
                raise BackupError(
                    f"Incomplete backup: unsupported /data target kind {resolved_data_target.kind!r}"
                )

            file_records["data.tar.gz"] = {
                "size": data_archive_path.stat().st_size,
                "sha256": data_sha256,
                "file_count": len(data_files),
                "entries": data_files,
                "target_kind": resolved_data_target.kind,
                "volume_name": resolved_data_target.volume_name,
                "host_dir": str(data_host_dir) if data_host_dir else None,
            }

            manifest_path = backup_dir / "backup-manifest.json"
            atomic_write_json(
                manifest_path,
                {
                    "complete": True,
                    "recoverable": True,
                    "created_at": utc_now_iso(self.wall_clock()),
                    "from_version": from_label,
                    "to_version": to_label,
                    "db_mode": db_mode,
                    "data_target_kind": resolved_data_target.kind,
                    "data_volume_name": resolved_data_target.volume_name,
                    "data_host_dir": str(data_host_dir) if data_host_dir else None,
                    "files": file_records,
                },
                mode=0o600,
            )

            return BackupResult(
                backup_dir=backup_dir,
                env_backup_path=backup_dir / ".env",
                env_sha256=file_records[".env"]["sha256"],
                compose_backup_path=backup_dir / "docker-compose.yml",
                db_dump_path=db_dump_path,
                db_sha256=db_sha256,
                db_toc_entries=db_toc_entries,
                db_mode=db_mode,
                manifest_path=manifest_path,
                data_archive_path=data_archive_path,
                data_sha256=data_sha256,
                data_files=data_files,
                data_target_kind=resolved_data_target.kind,
                data_volume_name=resolved_data_target.volume_name,
                data_host_dir=data_host_dir,
            )
        except BackupError:
            if backup_dir is not None:
                shutil.rmtree(backup_dir, ignore_errors=True)
            raise
        except OSError as exc:
            if backup_dir is not None:
                shutil.rmtree(backup_dir, ignore_errors=True)
            err_label = (
                "ENOSPC (No space left on device)"
                if exc.errno == errno.ENOSPC
                else (exc.strerror or type(exc).__name__)
            )
            raise BackupError(
                f"Incomplete backup: filesystem error while creating/writing backup ({err_label})"
            ) from exc
        except Exception:
            # Never leave a partial/unverified backup that could be mistaken as recoverable.
            if backup_dir is not None:
                shutil.rmtree(backup_dir, ignore_errors=True)
            raise

    def _backup_and_verify_docker_volume(
        self,
        volume_name: str,
        backup_dir: Path,
        *,
        helper_image_ref: str,
    ) -> tuple[Path, str, dict[str, str]]:
        """Stream a verified tar.gz backup of a Docker named volume without mounting the project dir."""
        if not DOCKER_VOLUME_NAME_RE.fullmatch(volume_name):
            raise BackupError(f"Invalid Docker volume name: {volume_name!r}")

        archive_path = backup_dir / "data.tar.gz"
        tmp_archive = backup_dir / ".data.tar.gz.tmp"
        cmd = [
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--user",
            "10001:10001",
            "--mount",
            f"type=volume,source={volume_name},target=/data,readonly",
            "--entrypoint",
            "python",
            helper_image_ref,
            "-c",
            _VOLUME_BACKUP_PY,
        ]
        try:
            res = self.run_cmd(
                cmd,
                cwd=self.config.compose_dir,
                stdout_path=tmp_archive,
                timeout=300,
            )
            if res.returncode != 0:
                tmp_archive.unlink(missing_ok=True)
                raise BackupError(
                    f"Incomplete backup: failed to archive /data volume {volume_name!r} "
                    f"(exit={res.returncode}): {self._redact(res.stderr.strip())}"
                )
            if not tmp_archive.is_file() or tmp_archive.stat().st_size == 0:
                tmp_archive.unlink(missing_ok=True)
                raise BackupError(
                    f"Incomplete backup: /data volume {volume_name!r} archive is empty"
                )
            os.replace(tmp_archive, archive_path)
            os.chmod(archive_path, 0o600)
        except BackupError:
            tmp_archive.unlink(missing_ok=True)
            archive_path.unlink(missing_ok=True)
            raise
        except OSError as exc:
            tmp_archive.unlink(missing_ok=True)
            archive_path.unlink(missing_ok=True)
            err_label = (
                "ENOSPC (No space left on device)"
                if exc.errno == errno.ENOSPC
                else (exc.strerror or type(exc).__name__)
            )
            raise BackupError(
                f"Incomplete backup: failed to write /data volume archive ({err_label})"
            ) from exc

        verified_entries = self._verify_data_archive(archive_path)
        return archive_path, sha256_file(archive_path), verified_entries

    def _restore_docker_volume_from_archive(
        self,
        archive_path: Path,
        volume_name: str,
        *,
        helper_image_ref: str,
        expected_archive_sha256: str | None = None,
        expected_files: Mapping[str, str] | None = None,
        run_cmd: Callable[..., CommandResult] | None = None,
    ) -> dict[str, str]:
        """Restore a verified tar.gz archive into a Docker named volume as non-root 10001:10001."""
        if not DOCKER_VOLUME_NAME_RE.fullmatch(volume_name):
            raise BackupError(f"Invalid Docker volume name: {volume_name!r}")
        if not archive_path.is_file() or archive_path.stat().st_size == 0:
            raise BackupError(f"/data backup archive missing or empty: {archive_path}")
        if expected_archive_sha256 and sha256_file(archive_path) != expected_archive_sha256:
            raise BackupError("/data backup archive checksum verification failed")

        verified_entries = self._verify_data_archive(archive_path, expected_files)
        runner = run_cmd or self.run_cmd
        cmd = [
            "docker",
            "run",
            "--rm",
            "-i",
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--user",
            "10001:10001",
            "--mount",
            f"type=volume,source={volume_name},target=/data",
            "--entrypoint",
            "python",
            helper_image_ref,
            "-c",
            _VOLUME_RESTORE_PY,
        ]
        res = runner(
            cmd,
            cwd=self.config.compose_dir,
            input_bytes=archive_path.read_bytes(),
            timeout=300,
        )
        if res.returncode != 0:
            raise BackupError(
                f"Failed to restore /data volume {volume_name!r} (exit={res.returncode}): "
                f"{self._redact(res.stderr.strip())}"
            )
        try:
            restored_hashes = json.loads(res.stdout)
        except Exception as exc:
            raise BackupError(
                f"Invalid verification JSON from /data volume restore ({type(exc).__name__})"
            ) from exc
        if not isinstance(restored_hashes, dict) or restored_hashes != verified_entries:
            raise BackupError(
                f"Restored /data volume {volume_name!r} checksums do not match backup manifest"
            )
        return verified_entries

    def _backup_and_verify_data_dir(
        self, data_dir: Path, backup_dir: Path
    ) -> tuple[Path, str, dict[str, str]]:
        if not data_dir.is_dir():
            raise BackupError(
                f"Incomplete backup: configured MI_HEALTH_DATA_DIR does not exist: {data_dir}"
            )
        expected_files: dict[str, str] = {}
        file_payloads: list[tuple[str, bytes]] = []
        for item in sorted(data_dir.rglob("*")):
            if item.is_symlink():
                raise BackupError(
                    f"Incomplete backup: refusing symlink inside /data directory: {item.name}"
                )
            if not item.is_file():
                continue
            rel = item.relative_to(data_dir).as_posix()
            raw = item.read_bytes()
            expected_files[rel] = hashlib.sha256(raw).hexdigest()
            file_payloads.append((rel, raw))

        archive_path = backup_dir / "data.tar.gz"
        tmp_archive = backup_dir / ".data.tar.gz.tmp"
        try:
            fd = os.open(str(tmp_archive), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            fd_owned = True
            try:
                os.fchmod(fd, 0o600)
                out_fh = os.fdopen(fd, "wb")
                fd_owned = False
                with out_fh:
                    with tarfile.open(fileobj=out_fh, mode="w:gz") as tf:
                        for rel, raw in file_payloads:
                            info = tarfile.TarInfo(name=rel)
                            info.size = len(raw)
                            info.mode = 0o600
                            tf.addfile(info, io.BytesIO(raw))
                    out_fh.flush()
                    os.fsync(out_fh.fileno())
            finally:
                if fd_owned:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            os.replace(tmp_archive, archive_path)
            os.chmod(archive_path, 0o600)
        except OSError as exc:
            tmp_archive.unlink(missing_ok=True)
            archive_path.unlink(missing_ok=True)
            err_label = "ENOSPC (No space left on device)" if exc.errno == errno.ENOSPC else (
                exc.strerror or type(exc).__name__
            )
            raise BackupError(
                f"Incomplete backup: failed to write /data archive ({err_label})"
            ) from exc
        except Exception as exc:
            tmp_archive.unlink(missing_ok=True)
            archive_path.unlink(missing_ok=True)
            raise BackupError(
                f"Incomplete backup: failed to create /data archive ({type(exc).__name__})"
            ) from exc

        if not archive_path.is_file() or archive_path.stat().st_size == 0:
            archive_path.unlink(missing_ok=True)
            raise BackupError("Incomplete backup: /data archive is empty")

        verified_entries = self._verify_data_archive(archive_path, expected_files)
        return archive_path, sha256_file(archive_path), verified_entries

    @staticmethod
    def _validate_safe_tar_relpath(raw_name: str) -> PurePosixPath:
        cleaned = raw_name
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        rel = PurePosixPath(cleaned)
        if not cleaned or rel.is_absolute() or ".." in rel.parts or "." in rel.parts:
            raise BackupError(
                f"Unsafe path in /data backup archive: {raw_name!r}"
            )
        return rel

    def _verify_data_archive(
        self,
        archive_path: Path,
        expected_files: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        if not archive_path.is_file() or archive_path.stat().st_size == 0:
            raise BackupError("Data backup verification failed: archive missing or empty")
        actual: dict[str, str] = {}
        try:
            with tarfile.open(archive_path, "r:gz") as tf:
                for member in tf.getmembers():
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise BackupError(
                            f"Data backup verification failed: unsupported tar member type for {member.name!r}"
                        )
                    rel = self._validate_safe_tar_relpath(member.name).as_posix()
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        raise BackupError(
                            f"Data backup verification failed: unreadable entry {rel!r}"
                        )
                    raw = extracted.read()
                    actual[rel] = hashlib.sha256(raw).hexdigest()
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError(
                f"Data backup verification failed: corrupt archive ({type(exc).__name__})"
            ) from exc

        if expected_files is not None and actual != dict(expected_files):
            raise BackupError(
                "Data backup verification failed: archive contents do not match source /data checksums"
            )
        return actual

    def _restore_data_from_archive(
        self,
        archive_path: Path,
        target_data_dir: Path,
        *,
        expected_archive_sha256: str | None = None,
        expected_files: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        if not archive_path.is_file() or archive_path.stat().st_size == 0:
            raise BackupError(f"/data backup archive missing or empty: {archive_path}")
        if expected_archive_sha256 and sha256_file(archive_path) != expected_archive_sha256:
            raise BackupError("/data backup archive checksum verification failed")

        extracted_payloads: dict[str, bytes] = {}
        actual_hashes: dict[str, str] = {}
        try:
            with tarfile.open(archive_path, "r:gz") as tf:
                for member in tf.getmembers():
                    if member.isdir():
                        continue
                    if not member.isfile():
                        raise BackupError(
                            f"Refusing unsupported entry type in /data archive: {member.name!r}"
                        )
                    rel = self._validate_safe_tar_relpath(member.name).as_posix()
                    fh = tf.extractfile(member)
                    if fh is None:
                        raise BackupError(f"Unable to read /data archive entry: {rel!r}")
                    raw = fh.read()
                    extracted_payloads[rel] = raw
                    actual_hashes[rel] = hashlib.sha256(raw).hexdigest()
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError(
                f"Failed to read /data backup archive ({type(exc).__name__})"
            ) from exc

        if expected_files is not None and actual_hashes != dict(expected_files):
            raise BackupError(
                "/data backup archive entries do not match manifest checksums"
            )

        resolved_target = target_data_dir.resolve()
        resolved_target.mkdir(parents=True, exist_ok=True)

        # Remove stray files not present in the verified backup.
        for existing in sorted(resolved_target.rglob("*"), reverse=True):
            if existing.is_file() or existing.is_symlink():
                rel_existing = existing.relative_to(resolved_target).as_posix()
                if rel_existing not in extracted_payloads:
                    existing.unlink(missing_ok=True)

        # Atomically write every backed-up file and verify its restored checksum.
        for rel, raw in sorted(extracted_payloads.items()):
            dest_file = (resolved_target / rel).resolve()
            if resolved_target not in dest_file.parents:
                raise BackupError(f"Refusing restore path outside target /data: {rel!r}")
            atomic_write_bytes(dest_file, raw, mode=0o600)
            if sha256_file(dest_file) != actual_hashes[rel]:
                raise BackupError(f"Restored /data file checksum mismatch: {rel!r}")

        return actual_hashes

    def _restore_db_from_backup(
        self,
        dump_path: Path,
        db_mode: str,
        *,
        expected_sha256: str | None = None,
        compose_dir: Path | None = None,
        compose_file: Path | None = None,
        env_file: Path | None = None,
        run_cmd: Callable[..., CommandResult] | None = None,
        which: Callable[[str], str | None] | None = None,
        isolated_target: bool = False,
    ) -> None:
        if not dump_path.is_file() or dump_path.stat().st_size == 0:
            raise BackupError(f"Database backup missing or empty: {dump_path}")
        if expected_sha256 and sha256_file(dump_path) != expected_sha256:
            raise BackupError("Database backup checksum verification failed before restore")

        runner = run_cmd or self.run_cmd
        which_fn = which or self.which
        eff_compose_dir = (compose_dir or self.config.compose_dir).resolve()
        eff_compose_file = (compose_file or self.config.compose_file).resolve()
        eff_env_file = (env_file or self.config.env_file).resolve()

        if self.config.db_restore_cmd:
            cmd = shlex.split(self.config.db_restore_cmd)
            env: dict[str, str] = {"MI_HEALTH_BACKUP_INPUT": str(dump_path)}
            if self.config.restore_database_url:
                env["MI_HEALTH_RESTORE_DATABASE_URL"] = self.config.restore_database_url
            res = runner(cmd, cwd=eff_compose_dir, env=env, timeout=600)
            if res.returncode != 0:
                raise BackupError(
                    f"Custom database restore failed (exit={res.returncode}): "
                    f"{self._redact(res.stderr.strip())}"
                )
            return

        with dump_path.open("rb") as fh:
            magic = fh.read(5)
        if magic != b"PGDMP":
            raise BackupError(
                "Database backup does not start with PostgreSQL custom archive header (PGDMP)"
            )

        if db_mode == "compose":
            # Atomic single-transaction restore preserving original object owners and
            # least-privilege GRANT/REVOKE ACLs (never pass --no-owner or --no-privileges).
            cmd = [
                "docker",
                "compose",
                "-f",
                str(eff_compose_file),
                "--env-file",
                str(eff_env_file),
                "exec",
                "-T",
                "postgres",
                "sh",
                "-c",
                'PGPASSWORD="${POSTGRES_PASSWORD:-}" pg_restore --clean --if-exists --single-transaction --exit-on-error -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-mi_health_link}"',
            ]
            res = runner(
                cmd,
                cwd=eff_compose_dir,
                input_bytes=dump_path.read_bytes(),
                timeout=600,
            )
        elif db_mode == "external":
            if not isolated_target:
                if self.config.external_db_restore_mode != "dedicated":
                    raise BackupError(
                        "Refusing destructive pg_restore --clean against external PostgreSQL: "
                        "MI_HEALTH_EXTERNAL_DB_RESTORE_MODE must be explicitly set to 'dedicated' "
                        "to avoid overwriting shared databases."
                    )
                if not self.config.restore_database_url:
                    raise BackupError(
                        "Refusing external PostgreSQL restore without explicit "
                        "MI_HEALTH_RESTORE_DATABASE_URL (owner/admin DSN)."
                    )
            pg_restore_bin = which_fn("pg_restore")
            if not pg_restore_bin:
                raise BackupError(
                    "External PostgreSQL restore requires host 'pg_restore'"
                )
            env_vals = parse_env_file(eff_env_file) if eff_env_file.is_file() else {}
            dsn = (
                self.config.restore_database_url
                or env_vals.get("MI_HEALTH_RESTORE_DATABASE_URL")
                or (env_vals.get("DATABASE_URL") if isolated_target else None)
            )
            if not dsn:
                raise BackupError(
                    "External PostgreSQL restore requires MI_HEALTH_RESTORE_DATABASE_URL"
                )
            pg_env = (
                parse_postgres_dsn_to_pg_env(dsn)
                if isolated_target
                else self._validate_external_restore_dsn(dsn)
            )
            res = runner(
                [
                    pg_restore_bin,
                    "--clean",
                    "--if-exists",
                    "--single-transaction",
                    "--exit-on-error",
                    str(dump_path),
                ],
                cwd=eff_compose_dir,
                env=pg_env,
                timeout=600,
            )
        else:
            raise BackupError(
                f"Automated database restore is unsupported for db_mode={db_mode!r}"
            )

        if res.returncode != 0:
            raise BackupError(
                f"PostgreSQL restore (pg_restore) failed (exit={res.returncode}): "
                f"{self._redact(res.stderr.strip())}"
            )

    def restore_backup(
        self,
        backup_dir: Path,
        *,
        target_compose_dir: Path | None = None,
        target_data_dir: Path | None = None,
        target_data_volume: str | None = None,
        run_cmd: Callable[..., CommandResult] | None = None,
        which: Callable[[str], str | None] | None = None,
    ) -> dict[str, Any]:
        """Restore a verified backup (config, database, and /data) to the target paths."""
        resolved_backup = Path(backup_dir).resolve()
        manifest_path = resolved_backup / "backup-manifest.json"
        if not manifest_path.is_file():
            raise BackupError(
                f"Backup is incomplete or unrecoverable: missing {manifest_path}"
            )
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise BackupError(
                f"Backup manifest is invalid JSON ({type(exc).__name__})"
            ) from exc
        if not isinstance(manifest, dict):
            raise BackupError("Backup manifest root must be a JSON object")
        if manifest.get("complete") is False or manifest.get("recoverable") is False:
            raise BackupError("Refusing to restore backup marked incomplete/unrecoverable")

        files_meta = manifest.get("files")
        if not isinstance(files_meta, Mapping):
            raise BackupError("Backup manifest missing 'files' metadata")

        isolated_target = target_compose_dir is not None
        dst_compose_dir = (
            Path(target_compose_dir).resolve()
            if target_compose_dir is not None
            else self.config.compose_dir
        )
        dst_compose_dir.mkdir(parents=True, exist_ok=True)
        dst_env_file = (
            dst_compose_dir / ".env"
            if target_compose_dir is not None
            else self.config.env_file
        )
        dst_compose_file = (
            dst_compose_dir / "docker-compose.yml"
            if target_compose_dir is not None
            else self.config.compose_file
        )
        dst_data_dir = (
            Path(target_data_dir).resolve()
            if target_data_dir is not None
            else self.config.data_dir
        )

        # For in-place restore on a live stack, stop app writers BEFORE mutating DB or /data.
        if not isolated_target:
            self._stop_app_services(run_cmd=run_cmd)

        # 1. Restore and verify configuration files (.env, docker-compose.yml, optional override).
        for rel_name, dst_path, mode in (
            (".env", dst_env_file, 0o600),
            ("docker-compose.yml", dst_compose_file, 0o644),
            (
                "docker-compose.override.yml",
                dst_compose_dir / "docker-compose.override.yml",
                0o644,
            ),
        ):
            meta = files_meta.get(rel_name)
            src_path = resolved_backup / rel_name
            if meta is None:
                if rel_name in {".env", "docker-compose.yml"}:
                    raise BackupError(f"Backup manifest missing required file {rel_name!r}")
                continue
            if not src_path.is_file():
                raise BackupError(f"Backup missing file {rel_name!r}")
            expected_sha = str(meta.get("sha256") or "")
            raw = src_path.read_bytes()
            if expected_sha and hashlib.sha256(raw).hexdigest() != expected_sha:
                raise BackupError(f"Backup checksum mismatch for {rel_name!r}")
            atomic_write_bytes(dst_path, raw, mode=mode)
            if expected_sha and sha256_file(dst_path) != expected_sha:
                raise BackupError(f"Restored file checksum mismatch for {rel_name!r}")

        restored_env_vals = parse_env_file(dst_env_file)
        restored_image_ref = restored_env_vals.get("MI_HEALTH_IMAGE", "").strip()

        # 2. Restore and verify /data archive when present in backup.
        data_restored = False
        data_meta = files_meta.get("data.tar.gz")
        if isinstance(data_meta, Mapping):
            expected_entries = (
                data_meta.get("entries")
                if isinstance(data_meta.get("entries"), Mapping)
                else None
            )
            expected_data_sha = str(data_meta.get("sha256") or "") or None
            backup_data_kind = str(
                data_meta.get("target_kind")
                or manifest.get("data_target_kind")
                or "host_dir"
            )
            eff_volume = (
                target_data_volume
                or str(
                    data_meta.get("volume_name")
                    or manifest.get("data_volume_name")
                    or ""
                ).strip()
                or None
            )
            recorded_host_dir_raw = str(
                data_meta.get("host_dir") or manifest.get("data_host_dir") or ""
            ).strip()
            eff_host_dir = (
                dst_data_dir
                if dst_data_dir is not None
                else (Path(recorded_host_dir_raw).resolve() if recorded_host_dir_raw else None)
            )
            if target_data_dir is not None or (
                backup_data_kind == "host_dir" and eff_host_dir is not None
            ):
                assert eff_host_dir is not None
                validated_dst = self._validate_host_data_dir(
                    eff_host_dir, must_exist=False, compose_dir=dst_compose_dir
                )
                self._restore_data_from_archive(
                    resolved_backup / "data.tar.gz",
                    validated_dst,
                    expected_archive_sha256=expected_data_sha,
                    expected_files=expected_entries,
                )
                dst_data_dir = validated_dst
                data_restored = True
            elif backup_data_kind == "docker_volume" and eff_volume:
                if not restored_image_ref:
                    raise BackupError(
                        "Cannot restore /data Docker volume without MI_HEALTH_IMAGE in restored .env"
                    )
                self._restore_docker_volume_from_archive(
                    resolved_backup / "data.tar.gz",
                    eff_volume,
                    helper_image_ref=restored_image_ref,
                    expected_archive_sha256=expected_data_sha,
                    expected_files=expected_entries,
                    run_cmd=run_cmd,
                )
                data_restored = True
            else:
                raise BackupError(
                    "Backup contains /data archive but no target data directory or Docker volume was resolved"
                )

        # 3. Restore database dump when present in backup.
        db_restored = False
        db_meta = files_meta.get("db.dump")
        db_mode = str(manifest.get("db_mode") or "compose")
        if isinstance(db_meta, Mapping):
            self._restore_db_from_backup(
                resolved_backup / "db.dump",
                db_mode,
                expected_sha256=str(db_meta.get("sha256") or "") or None,
                compose_dir=dst_compose_dir,
                compose_file=dst_compose_file,
                env_file=dst_env_file,
                run_cmd=run_cmd,
                which=which,
                isolated_target=isolated_target,
            )
            db_restored = True

        return {
            "outcome": "restored",
            "backup_dir": str(resolved_backup),
            "target_compose_dir": str(dst_compose_dir),
            "target_data_dir": str(dst_data_dir) if dst_data_dir else None,
            "target_data_volume": target_data_volume or manifest.get("data_volume_name"),
            "restored_image": restored_image_ref,
            "from_version": manifest.get("from_version"),
            "db_restored": db_restored,
            "data_restored": data_restored,
        }

    def _copy_and_verify_file(self, src: Path, dst: Path) -> None:
        src_sha = sha256_file(src)
        data = src.read_bytes()
        atomic_write_bytes(dst, data, mode=0o600)
        if not dst.is_file() or dst.stat().st_size == 0:
            raise BackupError(f"Backup verification failed: {dst.name} is empty")
        dst_sha = sha256_file(dst)
        if dst_sha != src_sha:
            raise BackupError(
                f"Backup verification failed: checksum mismatch for {dst.name}"
            )

    def _run_custom_db_backup(self, dump_path: Path) -> None:
        assert self.config.db_backup_cmd is not None
        cmd = shlex.split(self.config.db_backup_cmd)
        env: dict[str, str] = {"MI_HEALTH_BACKUP_OUTPUT": str(dump_path)}
        if self.config.backup_database_url:
            env["MI_HEALTH_BACKUP_DATABASE_URL"] = self.config.backup_database_url
        if self.config.database_url:
            env["DATABASE_URL"] = self.config.database_url
        res = self.run_cmd(cmd, cwd=self.config.compose_dir, env=env, timeout=600)
        if res.returncode != 0:
            raise BackupError(
                f"Custom database backup failed (exit={res.returncode}): "
                f"{self._redact(res.stderr.strip())}"
            )
        if not dump_path.is_file() or dump_path.stat().st_size == 0:
            raise BackupError("Custom database backup produced no dump file")
        os.chmod(dump_path, 0o600)

    def _run_pg_dump(self, dump_path: Path, db_mode: str) -> None:
        if db_mode == "compose":
            res = self.run_cmd(
                self._compose_cmd(
                    "exec",
                    "-T",
                    "postgres",
                    "sh",
                    "-c",
                    'PGPASSWORD="${POSTGRES_PASSWORD:-}" pg_dump -Fc -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-mi_health_link}"',
                ),
                cwd=self.config.compose_dir,
                stdout_path=dump_path,
                timeout=600,
            )
        else:
            pg_dump_bin = self.which("pg_dump")
            if not pg_dump_bin:
                raise BackupError(
                    "External PostgreSQL backup requires host 'pg_dump' "
                    "(install postgresql-client or configure MI_HEALTH_DB_BACKUP_CMD)"
                )
            pg_env = parse_postgres_dsn_to_pg_env(self._effective_external_dsn())
            # Create with 0600 before pg_dump writes so dump is never world-readable.
            fd = os.open(str(dump_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            os.close(fd)
            res = self.run_cmd(
                [pg_dump_bin, "-Fc", "-f", str(dump_path)],
                cwd=self.config.compose_dir,
                env=pg_env,
                timeout=600,
            )

        if res.returncode != 0:
            dump_path.unlink(missing_ok=True)
            raise BackupError(
                f"PostgreSQL backup (pg_dump) failed (exit={res.returncode}): "
                f"{self._redact(res.stderr.strip())}"
            )
        if not dump_path.is_file() or dump_path.stat().st_size == 0:
            raise BackupError("PostgreSQL backup failed: dump file is empty")
        os.chmod(dump_path, 0o600)

    def _verify_db_backup(self, dump_path: Path, db_mode: str, *, custom: bool) -> int:
        if not dump_path.is_file() or dump_path.stat().st_size == 0:
            raise BackupError("Database backup verification failed: dump file missing/empty")

        if custom and self.config.db_verify_cmd:
            cmd = shlex.split(self.config.db_verify_cmd)
            res = self.run_cmd(
                cmd,
                cwd=self.config.compose_dir,
                env={"MI_HEALTH_BACKUP_OUTPUT": str(dump_path)},
                timeout=120,
            )
            if res.returncode != 0:
                raise BackupError(
                    f"Custom database backup verification failed (exit={res.returncode}): "
                    f"{self._redact(res.stderr.strip())}"
                )
            return 1

        with dump_path.open("rb") as fh:
            magic = fh.read(5)
        if magic != b"PGDMP":
            raise BackupError(
                "Database backup verification failed: dump does not start with PostgreSQL custom archive header (PGDMP)"
            )

        pg_restore_bin = self.which("pg_restore")
        if pg_restore_bin:
            res = self.run_cmd(
                [pg_restore_bin, "--list", str(dump_path)],
                cwd=self.config.compose_dir,
                timeout=120,
            )
        elif db_mode == "compose":
            res = self.run_cmd(
                self._compose_cmd("exec", "-T", "postgres", "pg_restore", "--list"),
                cwd=self.config.compose_dir,
                input_bytes=dump_path.read_bytes(),
                timeout=120,
            )
        else:
            raise BackupError(
                "Database backup verification failed: 'pg_restore' not found on host"
            )

        if res.returncode != 0:
            raise BackupError(
                f"Database backup verification (pg_restore --list) failed (exit={res.returncode}): "
                f"{self._redact(res.stderr.strip())}"
            )
        toc_entries = [
            line.strip()
            for line in res.stdout.splitlines()
            if line.strip() and not line.strip().startswith(";")
        ]
        if not toc_entries:
            raise BackupError(
                "Database backup verification failed: archive TOC contains no entries"
            )
        return len(toc_entries)

    def pull_and_verify_image(self, manifest: ReleaseManifest) -> str:
        target_ref = manifest.pinned_ref
        pull_res = self.run_cmd(
            ["docker", "pull", target_ref],
            cwd=self.config.compose_dir,
            timeout=600,
        )
        if pull_res.returncode != 0:
            raise DeployError(
                f"Failed to pull digest-pinned image {target_ref} (exit={pull_res.returncode}): "
                f"{self._redact(pull_res.stderr.strip())}"
            )

        inspect_res = self.run_cmd(
            ["docker", "image", "inspect", target_ref],
            cwd=self.config.compose_dir,
            timeout=30,
        )
        if inspect_res.returncode != 0:
            raise DeployError(
                f"Failed to inspect pulled image {target_ref}: "
                f"{self._redact(inspect_res.stderr.strip())}"
            )
        try:
            inspected = json.loads(inspect_res.stdout)
        except Exception as exc:
            raise DeployError(
                f"Invalid JSON from docker image inspect: {type(exc).__name__}"
            ) from exc

        if not isinstance(inspected, list) or not inspected or not isinstance(inspected[0], dict):
            raise DeployError("Unexpected docker image inspect output")

        img = inspected[0]
        expected_repo_digest = f"{manifest.image}@{manifest.digest}"
        repo_digests = img.get("RepoDigests") or []
        if expected_repo_digest not in repo_digests:
            raise DeployError(
                f"Pulled image RepoDigests {repo_digests!r} do not contain "
                f"expected digest {expected_repo_digest!r}"
            )

        labels = ((img.get("Config") or {}).get("Labels") or {})
        if isinstance(labels, dict):
            oci_version = str(labels.get("org.opencontainers.image.version") or "").strip()
            if oci_version:
                normalized = oci_version[1:] if oci_version.startswith("v") else oci_version
                if normalized != str(manifest.version):
                    raise DeployError(
                        f"Pulled image OCI version label {oci_version!r} does not match "
                        f"manifest version {manifest.version}"
                    )
            schema_label = str(labels.get("io.mi-health-link.schema-version") or "").strip()
            if schema_label and schema_label != str(manifest.schema_version):
                raise DeployError(
                    f"Pulled image schema-version label {schema_label!r} does not match "
                    f"manifest schema_version {manifest.schema_version}"
                )

        image_id = str(img.get("Id") or "")
        if not image_id:
            raise DeployError("Pulled image metadata missing Id")
        return image_id

    def run_new_image_migration_probe(self, manifest: ReleaseManifest) -> None:
        if not self.config.image_migration_check_cmd:
            return
        cmd_args = shlex.split(self.config.image_migration_check_cmd)
        if not cmd_args:
            return
        run_args = self._compose_cmd(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--entrypoint",
            "/usr/local/bin/docker-entrypoint.sh",
            "mcp",
            *cmd_args,
        )
        # Override MI_HEALTH_IMAGE strictly in subprocess env to test the new image
        # without mutating .env yet.
        res = self.run_cmd(
            run_args,
            cwd=self.config.compose_dir,
            env={"MI_HEALTH_IMAGE": manifest.pinned_ref},
            timeout=90,
        )
        if res.returncode != 0:
            raise MigrationCheckError(
                f"New-image migration check failed (exit={res.returncode}): "
                f"{self._redact(res.stderr.strip())}"
            )
        status = parse_migration_status_json(res.stdout, source="new_image_migration_check")
        if status.schema_version != manifest.schema_version:
            raise MigrationCheckError(
                f"New-image migration check schema_version={status.schema_version} "
                f"mismatches manifest schema_version={manifest.schema_version}"
            )
        if status.migration_required or status.pending_migrations:
            raise MigrationCheckError(
                f"New-image migration check reported pending migrations: "
                f"{list(status.pending_migrations)}"
            )

    def _inspect_service_container(self, service: str) -> dict[str, Any] | None:
        ps_res = self.run_cmd(
            self._compose_cmd("ps", "-q", service),
            cwd=self.config.compose_dir,
            timeout=20,
        )
        if ps_res.returncode != 0:
            return None
        cid = ps_res.stdout.strip().splitlines()[0].strip() if ps_res.stdout.strip() else ""
        if not cid:
            return None
        insp_res = self.run_cmd(
            ["docker", "inspect", cid],
            cwd=self.config.compose_dir,
            timeout=20,
        )
        if insp_res.returncode != 0:
            return None
        try:
            data = json.loads(insp_res.stdout)
        except Exception:
            return None
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return data[0]
        return None

    def wait_for_services_healthy(
        self,
        expected_image_id: str | None = None,
        timeout_seconds: int | None = None,
    ) -> tuple[bool, str]:
        timeout = (
            self.config.health_timeout_seconds
            if timeout_seconds is None
            else timeout_seconds
        )
        deadline = self.clock() + timeout
        last_reason = "healthcheck timed out"

        while True:
            service_ok: dict[str, bool] = {}
            failed_fast = False

            for svc in TARGET_APP_SERVICES:
                info = self._inspect_service_container(svc)
                if info is None:
                    service_ok[svc] = False
                    last_reason = f"service {svc!r} container not found"
                    continue

                if expected_image_id and info.get("Image") != expected_image_id:
                    service_ok[svc] = False
                    last_reason = f"service {svc!r} is not running expected image"
                    continue

                state = info.get("State") or {}
                run_status = state.get("Status")
                if run_status in {"exited", "dead"}:
                    return False, f"service {svc!r} container state is {run_status!r}"
                if run_status != "running":
                    service_ok[svc] = False
                    last_reason = f"service {svc!r} container state is {run_status!r}"
                    continue

                health = state.get("Health")
                if not isinstance(health, dict):
                    return False, f"service {svc!r} container has no Docker healthcheck"
                health_status = health.get("Status")
                if health_status == "unhealthy":
                    last_reason = f"service {svc!r} reported unhealthy"
                    failed_fast = True
                    break
                if health_status == "healthy":
                    service_ok[svc] = True
                else:
                    service_ok[svc] = False
                    last_reason = f"service {svc!r} health is {health_status!r}"

            if failed_fast:
                return False, last_reason

            if all(service_ok.get(svc, False) for svc in TARGET_APP_SERVICES):
                http_ok, http_reason = self.http_health_check(self.config.mcp_port, 3.0)
                if http_ok:
                    return True, "mcp and sync healthy"
                last_reason = f"mcp HTTP /health check failed: {http_reason}"

            if self.clock() >= deadline:
                return False, last_reason
            self.sleep(self.config.health_poll_seconds)

    def _stop_app_services(
        self,
        *,
        run_cmd: Callable[..., CommandResult] | None = None,
    ) -> None:
        """Stop ONLY mcp and sync writers before DB / /data restore (never touch infra services)."""
        runner = run_cmd or self.run_cmd
        res = runner(
            self._compose_cmd("stop", *TARGET_APP_SERVICES),
            cwd=self.config.compose_dir,
            timeout=120,
        )
        if res.returncode != 0:
            raise DeployError(
                f"docker compose stop for {TARGET_APP_SERVICES} failed (exit={res.returncode}): "
                f"{self._redact(res.stderr.strip())}"
            )

    def _deploy_app_services(self, *, force_recreate: bool = False) -> None:
        args = ["up", "-d", "--no-deps", "--no-build", "--pull", "never"]
        if force_recreate:
            args.append("--force-recreate")
        args.extend(TARGET_APP_SERVICES)
        res = self.run_cmd(
            self._compose_cmd(*args),
            cwd=self.config.compose_dir,
            timeout=180,
        )
        if res.returncode != 0:
            raise DeployError(
                f"docker compose up for {TARGET_APP_SERVICES} failed (exit={res.returncode}): "
                f"{self._redact(res.stderr.strip())}"
            )

    def rollback(
        self,
        backup: BackupResult,
        previous_image_id: str | None = None,
        previous_image_ref: str | None = None,
    ) -> tuple[bool, str]:
        """Stop target writers, restore .env + DB (atomic, ACL-preserving) + /data, and restart mcp + sync."""
        # 1. Stop mcp & sync writers FIRST to prevent concurrent writes or locks during restore.
        try:
            self._stop_app_services()
        except Exception as exc:
            return (
                False,
                f"failed to stop target writers ({', '.join(TARGET_APP_SERVICES)}) before rollback "
                f"restore (manual intervention required): {self._redact(str(exc))}",
            )

        # 2. Restore verified .env configuration.
        try:
            backup_bytes = backup.env_backup_path.read_bytes()
            if hashlib.sha256(backup_bytes).hexdigest() != backup.env_sha256:
                return False, "backup .env checksum verification failed during rollback"
            existing_mode = (
                (self.config.env_file.stat().st_mode & 0o777)
                if self.config.env_file.is_file()
                else 0o600
            )
            atomic_write_bytes(self.config.env_file, backup_bytes, mode=existing_mode or 0o600)
            if sha256_file(self.config.env_file) != backup.env_sha256:
                return False, "restored .env checksum mismatch after rollback write"
        except Exception as exc:
            return False, f"failed to restore .env during rollback ({type(exc).__name__})"

        # 3. Atomically restore PostgreSQL preserving original owners and GRANT/REVOKE ACLs.
        if backup.db_dump_path is not None:
            try:
                self._restore_db_from_backup(
                    backup.db_dump_path,
                    backup.db_mode,
                    expected_sha256=backup.db_sha256,
                )
            except Exception as exc:
                return (
                    False,
                    f"database restore failed during rollback (manual intervention required): "
                    f"{self._redact(str(exc))}",
                )

        # 4. Restore /data (isolated host dir OR Compose named volume as non-root 10001:10001).
        if backup.data_archive_path is not None:
            try:
                if backup.data_target_kind == "docker_volume" and backup.data_volume_name:
                    eff_helper = previous_image_ref or parse_env_file(self.config.env_file).get(
                        "MI_HEALTH_IMAGE", ""
                    ).strip()
                    if not eff_helper:
                        raise BackupError(
                            "missing previous pinned image reference for /data volume restore"
                        )
                    self._restore_docker_volume_from_archive(
                        backup.data_archive_path,
                        backup.data_volume_name,
                        helper_image_ref=eff_helper,
                        expected_archive_sha256=backup.data_sha256,
                        expected_files=backup.data_files or None,
                    )
                elif (self.config.data_dir or backup.data_host_dir) is not None:
                    eff_host_dir = self.config.data_dir or backup.data_host_dir
                    assert eff_host_dir is not None
                    validated_data = self._validate_host_data_dir(
                        eff_host_dir, must_exist=False
                    )
                    self._restore_data_from_archive(
                        backup.data_archive_path,
                        validated_data,
                        expected_archive_sha256=backup.data_sha256,
                        expected_files=backup.data_files or None,
                    )
                else:
                    raise BackupError(
                        "backup contains /data archive but rollback /data target is unknown"
                    )
            except Exception as exc:
                return (
                    False,
                    f"/data restore failed during rollback (manual intervention required): "
                    f"{self._redact(str(exc))}",
                )

        # 5. Redeploy original mcp + sync containers and verify dual health.
        try:
            self._deploy_app_services(force_recreate=True)
        except Exception as exc:
            return False, f"failed to restart original services during rollback: {self._redact(str(exc))}"

        ok, reason = self.wait_for_services_healthy(
            expected_image_id=previous_image_id,
            timeout_seconds=self.config.health_timeout_seconds,
        )
        if not ok:
            return False, f"rolled-back services did not recover cleanly: {reason}"
        return (
            True,
            "stopped target writers, atomically restored original config, database (with original ACLs/ownership), /data, image, and healthy mcp/sync services",
        )

    def prune_old_backups(self, keep_dir: Path | None = None) -> None:
        if not self.backups_root.is_dir():
            return
        dirs = sorted(
            (p for p in self.backups_root.iterdir() if p.is_dir()),
            key=lambda p: p.name,
            reverse=True,
        )
        for stale in dirs[self.config.backup_keep :]:
            if keep_dir is not None and stale.resolve() == keep_dir.resolve():
                continue
            shutil.rmtree(stale, ignore_errors=True)

    def _maybe_notify(self, title: str, message: str, dedup_key: str | None = None) -> None:
        if not self.config.ntfy_url:
            return
        state = self.load_state()
        if dedup_key and state.get("last_notified_key") == dedup_key:
            return
        try:
            self.send_ntfy(
                self.config.ntfy_url,
                self.config.ntfy_token,
                title,
                self._redact(message),
            )
            if dedup_key:
                state["last_notified_key"] = dedup_key
                state["last_notified_at"] = utc_now_iso(self.wall_clock())
                self.save_state(state)
        except Exception:
            # Notification delivery errors must never crash or corrupt update state.
            pass

    def verify_running_services_match_pin(self, installed: InstalledImage) -> str:
        """Verify mcp and sync are both running the exact same image matching the current .env pin.

        Prevents upgrading (and potentially rolling back to a mismatched/missing config)
        when services have drifted from each other or from MI_HEALTH_IMAGE.
        """
        pin_inspect_res = self.run_cmd(
            ["docker", "image", "inspect", installed.raw_ref],
            cwd=self.config.compose_dir,
            timeout=30,
        )
        if pin_inspect_res.returncode != 0:
            raise RuntimeMismatchError(
                f"Current pinned image {installed.raw_ref!r} is not present locally "
                f"(rollback would fail with --pull never): "
                f"{self._redact(pin_inspect_res.stderr.strip())}"
            )
        try:
            pin_data = json.loads(pin_inspect_res.stdout)
        except Exception as exc:
            raise RuntimeMismatchError(
                f"Invalid JSON from docker image inspect for pinned image: {type(exc).__name__}"
            ) from exc
        if not isinstance(pin_data, list) or not pin_data or not isinstance(pin_data[0], dict):
            raise RuntimeMismatchError(
                f"Unexpected docker image inspect output for pinned image {installed.raw_ref!r}"
            )
        pinned_img = pin_data[0]
        pinned_image_id = str(pinned_img.get("Id") or "").strip()
        if not pinned_image_id:
            raise RuntimeMismatchError(
                f"Current pinned image {installed.raw_ref!r} metadata missing Id"
            )
        if installed.digest:
            expected_repo_digest = f"{installed.image}@{installed.digest}"
            repo_digests = pinned_img.get("RepoDigests") or []
            if expected_repo_digest not in repo_digests:
                raise RuntimeMismatchError(
                    f"Local pinned image {installed.raw_ref!r} RepoDigests do not match "
                    f"expected digest {expected_repo_digest!r}"
                )

        running_ids: dict[str, str] = {}
        running_refs: dict[str, str] = {}
        inspected_containers: dict[str, dict[str, Any]] = {}
        for svc in TARGET_APP_SERVICES:
            info = self._inspect_service_container(svc)
            if info is None:
                raise RuntimeMismatchError(
                    f"Service {svc!r} container is missing; refusing upgrade until both mcp and sync are running the pinned image."
                )
            inspected_containers[svc] = info
            state = info.get("State") or {}
            run_status = state.get("Status")
            if run_status != "running":
                raise RuntimeMismatchError(
                    f"Service {svc!r} is not running (status={run_status!r}); refusing upgrade."
                )
            img_id = str(info.get("Image") or "").strip()
            if not img_id:
                raise RuntimeMismatchError(
                    f"Service {svc!r} container inspect missing running Image ID."
                )
            running_ids[svc] = img_id
            cfg = info.get("Config") or {}
            cfg_img = str(cfg.get("Image") or "").strip() if isinstance(cfg, dict) else ""
            if cfg_img:
                running_refs[svc] = cfg_img

        unique_ids = set(running_ids.values())
        if len(unique_ids) != 1:
            raise RuntimeMismatchError(
                "Running services 'mcp' and 'sync' are using different image IDs "
                f"(mcp={running_ids['mcp'][:19]}, sync={running_ids['sync'][:19]}); "
                "refusing upgrade to prevent inconsistent rollback."
            )

        shared_running_id = running_ids[TARGET_APP_SERVICES[0]]
        if shared_running_id != pinned_image_id:
            raise RuntimeMismatchError(
                f"Running mcp/sync image ({shared_running_id[:19]}) does not match "
                f"current pinned MI_HEALTH_IMAGE {installed.raw_ref!r} ({pinned_image_id[:19]}); "
                "reconcile containers with .env before upgrading."
            )

        for svc, cfg_img in running_refs.items():
            if cfg_img != installed.raw_ref:
                raise RuntimeMismatchError(
                    f"Running service {svc!r} Config.Image {cfg_img!r} does not match "
                    f"current pinned MI_HEALTH_IMAGE {installed.raw_ref!r}; "
                    "reconcile containers with .env before upgrading."
                )

        self._last_container_infos = inspected_containers
        return shared_running_id

    def _execute_verified_apply(
        self,
        installed: InstalledImage,
        manifest: ReleaseManifest,
        migration_status: MigrationStatus,
        decision: EligibilityDecision,
    ) -> tuple[int, dict[str, Any]]:
        # Defense-in-depth: never allow local_build or non-official images into apply/auto.
        if installed.local_build or installed.image != OFFICIAL_IMAGE_REPO:
            raise PinnedVersionError(
                f"Refusing to apply update onto local_build image {installed.raw_ref!r}; "
                f"pin MI_HEALTH_IMAGE to an official {OFFICIAL_IMAGE_REPO}:<X.Y.Z> release first."
            )

        # 0. Verify both mcp and sync are currently running the exact same image matching .env pin.
        try:
            previous_image_id = self.verify_running_services_match_pin(installed)
        except RuntimeMismatchError as exc:
            status = self.record_status_and_log(
                level="ERROR",
                outcome="blocked_runtime_mismatch",
                message=str(exc),
                installed=installed,
                manifest=manifest,
                migration_status=migration_status,
                decision=decision,
                extra={"error_type": type(exc).__name__},
            )
            return 1, status

        # 0.5. Fail-closed recovery precondition check BEFORE pull/backup/switch:
        # verify DB restore policy (protecting external shared DBs) and /data target isolation.
        _, data_target = self.verify_recovery_preconditions(
            installed, self._last_container_infos
        )

        # 1. Pull digest-pinned image & verify RepoDigests + OCI labels BEFORE backup/cutover.
        target_image_id = self.pull_and_verify_image(manifest)

        # 2. Optional read-only migration probe using newly pulled image BEFORE backup/cutover.
        self.run_new_image_migration_probe(manifest)

        # 3. Pre-update backup & verification (config + DB + /data) BEFORE any persistent mutation.
        backup = self.create_and_verify_backup(
            str(installed.version),
            str(manifest.version),
            data_target=data_target,
            helper_image_ref=installed.raw_ref,
        )

        # 4. Mutate .env atomically and replace ONLY mcp & sync; rollback on ANY failure.
        env_mutated = False
        try:
            atomic_update_env_var(
                self.config.env_file, "MI_HEALTH_IMAGE", manifest.pinned_ref
            )
            env_mutated = True
            self._deploy_app_services(force_recreate=False)
            healthy, health_reason = self.wait_for_services_healthy(
                expected_image_id=target_image_id
            )
            if not healthy:
                raise DeployError(f"Post-update health check failed: {health_reason}")
        except Exception as deploy_exc:
            if not env_mutated:
                raise
            now_iso = utc_now_iso(self.wall_clock())
            rb_ok, rb_reason = self.rollback(
                backup,
                previous_image_id=previous_image_id,
                previous_image_ref=installed.raw_ref,
            )
            outcome = "rolled_back" if rb_ok else "rollback_failed"
            safe_deploy_err = self._redact(str(deploy_exc))
            safe_rb_reason = self._redact(rb_reason)
            if rb_ok:
                msg = (
                    f"Update to v{manifest.version} failed ({safe_deploy_err}); "
                    f"rollback=succeeded: {safe_rb_reason}. "
                    f"Verified pre-update backup preserved at {backup.backup_dir}"
                )
            else:
                msg = (
                    f"Update to v{manifest.version} failed ({safe_deploy_err}); "
                    f"rollback=FAILED ({safe_rb_reason}). "
                    f"Manual intervention required; previous image={installed.raw_ref}; "
                    f"verified pre-update backup preserved at {backup.backup_dir}"
                )
                state = self.load_state()
                state.update(
                    {
                        "manual_intervention_required": True,
                        "manual_intervention_reason": safe_rb_reason,
                        "manual_intervention_at": now_iso,
                        "upgrade_error": safe_deploy_err,
                        "blocked_target_version": str(manifest.version),
                        "blocked_target_digest": manifest.digest,
                        "previous_image": installed.raw_ref,
                        "last_backup_dir": str(backup.backup_dir),
                    }
                )
                self.save_state(state)

            extra: dict[str, Any] = {
                "rollback_performed": True,
                "rollback_succeeded": rb_ok,
                "manual_intervention_required": not rb_ok,
                "upgrade_error": safe_deploy_err,
                "rollback_error": None if rb_ok else safe_rb_reason,
                "previous_image": installed.raw_ref,
                "last_backup_dir": str(backup.backup_dir),
                "last_rollback_at": now_iso,
                "failed_target_version": str(manifest.version),
                "failed_target_digest": manifest.digest,
            }
            status = self.record_status_and_log(
                level="ERROR",
                outcome=outcome,
                message=msg,
                installed=installed,
                manifest=manifest,
                migration_status=migration_status,
                decision=decision,
                extra=extra,
            )
            self._maybe_notify(
                f"Mi Health Link update rolled back (v{manifest.version})"
                if rb_ok
                else f"Mi Health Link rollback FAILED — manual intervention required (v{manifest.version})",
                msg,
            )
            return 1, status

        # 6. Success: clear any manual-intervention latch, update persistent state, status, log, and prune old backups.
        now_iso = utc_now_iso(self.wall_clock())
        state = self.load_state()
        for stale_latch_key in (
            "manual_intervention_required",
            "manual_intervention_reason",
            "manual_intervention_at",
            "upgrade_error",
            "blocked_target_version",
            "blocked_target_digest",
            "previous_image",
        ):
            state.pop(stale_latch_key, None)
        state.update(
            {
                "installed_version": str(manifest.version),
                "installed_digest": manifest.digest,
                "schema_version": manifest.schema_version,
                "last_update_at": now_iso,
                "last_backup_dir": str(backup.backup_dir),
            }
        )
        self.save_state(state)
        self.prune_old_backups(keep_dir=backup.backup_dir)

        new_installed = InstalledImage(
            raw_ref=manifest.pinned_ref,
            image=manifest.image,
            version=manifest.version,
            digest=manifest.digest,
        )
        msg = (
            f"Updated mcp and sync from v{installed.version} to v{manifest.version} "
            f"({manifest.digest[:19]}...); verified backup at {backup.backup_dir}"
        )
        status = self.record_status_and_log(
            level="INFO",
            outcome="updated",
            message=msg,
            installed=new_installed,
            manifest=manifest,
            migration_status=migration_status,
            decision=decision,
            extra={
                "last_backup_dir": str(backup.backup_dir),
                "last_update_at": now_iso,
                "rollback_performed": False,
            },
        )
        self._maybe_notify(
            f"Mi Health Link updated to v{manifest.version}",
            msg,
            dedup_key=f"updated:{manifest.version}:{manifest.digest}",
        )
        return 0, status

    def _select_candidate_manifest(
        self,
        manifests: Sequence[ReleaseManifest],
        installed: InstalledImage,
        migration_status: MigrationStatus | None,
        *,
        action: str,
        allow_non_patch: bool,
        target_version: str | None = None,
    ) -> tuple[ReleaseManifest, EligibilityDecision]:
        if target_version is not None:
            cleaned_target = target_version.strip()
            if PRERELEASE_SEMVER_RE.fullmatch(cleaned_target):
                raise ManifestValidationError(
                    f"Refusing prerelease target version {cleaned_target!r}"
                )
            normalized = cleaned_target[1:] if cleaned_target.startswith("v") else cleaned_target
            try:
                parsed_target = SemVer.parse(normalized)
            except ValueError as exc:
                raise ManifestValidationError(
                    f"Invalid target version {target_version!r}: {exc}"
                ) from exc
            for cand in manifests:
                if cand.version == parsed_target:
                    dec = evaluate_update_eligibility(
                        installed,
                        cand,
                        migration_status,
                        allow_non_patch_manual=allow_non_patch,
                    )
                    return cand, dec
            raise ManifestValidationError(
                f"Requested target version {parsed_target} not found in official stable releases"
            )

        evaluated = [
            (
                cand,
                evaluate_update_eligibility(
                    installed,
                    cand,
                    migration_status,
                    allow_non_patch_manual=allow_non_patch,
                ),
            )
            for cand in manifests
        ]

        if action == "run" and self.config.mode == "auto":
            for cand, dec in evaluated:
                if dec.update_available and dec.auto_eligible:
                    return cand, dec
            return evaluated[0]

        if action == "apply":
            for cand, dec in evaluated:
                if dec.update_available and dec.manual_apply_eligible:
                    return cand, dec
            return evaluated[0]

        return evaluated[0]

    def run(
        self,
        *,
        action: str = "run",
        scheduled: bool = False,
        allow_non_patch: bool = False,
        target_version: str | None = None,
        backup_dir: Path | None = None,
        target_compose_dir: Path | None = None,
        target_data_dir: Path | None = None,
        target_data_volume: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if action == "status":
            data = self.read_status()
            if not data:
                return 0, {
                    "outcome": "never_checked",
                    "mode": self.config.mode,
                    "message": "No update check has been recorded yet.",
                }
            return 0, data

        if action == "run" and self.config.mode == "manual" and scheduled:
            status = self.record_status_and_log(
                level="INFO",
                outcome="skipped_manual",
                message="Scheduled update check skipped because MI_HEALTH_UPDATE_MODE=manual.",
            )
            return 0, status

        try:
            with UpdaterLock(self.lock_path):
                if action == "backup":
                    installed = self.resolve_installed_image()
                    inspected: dict[str, dict[str, Any]] = {}
                    for svc in TARGET_APP_SERVICES:
                        info = self._inspect_service_container(svc)
                        if info is not None:
                            inspected[svc] = info
                    data_target = self.resolve_data_target(inspected)
                    backup = self.create_and_verify_backup(
                        str(installed.version),
                        "manual-backup",
                        data_target=data_target,
                        helper_image_ref=installed.raw_ref,
                    )
                    status = self.record_status_and_log(
                        level="INFO",
                        outcome="backup_verified",
                        message=f"Verified config, database, and /data backup created at {backup.backup_dir}",
                        installed=installed,
                        extra={
                            "last_backup_dir": str(backup.backup_dir),
                            "db_mode": backup.db_mode,
                            "db_toc_entries": backup.db_toc_entries,
                            "data_target_kind": backup.data_target_kind,
                            "data_volume_name": backup.data_volume_name,
                        },
                    )
                    return 0, status

                if action == "restore":
                    if backup_dir is None:
                        raise BackupError("restore requires --backup-dir")
                    restored = self.restore_backup(
                        backup_dir,
                        target_compose_dir=target_compose_dir,
                        target_data_dir=target_data_dir,
                        target_data_volume=target_data_volume,
                    )
                    if target_compose_dir is None:
                        state = self.load_state()
                        if state.get("manual_intervention_required"):
                            for stale_latch_key in (
                                "manual_intervention_reason",
                                "manual_intervention_at",
                                "upgrade_error",
                                "blocked_target_version",
                                "blocked_target_digest",
                                "previous_image",
                            ):
                                state.pop(stale_latch_key, None)
                            state["manual_intervention_required"] = False
                            state["last_restored_at"] = utc_now_iso(self.wall_clock())
                            self.save_state(state)
                    status = self.record_status_and_log(
                        level="INFO",
                        outcome="restored",
                        message=f"Restored verified backup from {restored['backup_dir']}",
                        extra=restored,
                    )
                    return 0, status

                # Fail-closed latch: after an unrecovered rollback/restore failure, refuse
                # further automatic upgrades until an operator intervenes.
                if action == "run" and self.config.mode == "auto":
                    state = self.load_state()
                    if state.get("manual_intervention_required") is True:
                        blocked_ver = state.get("blocked_target_version") or "unknown"
                        blocked_digest = state.get("blocked_target_digest") or ""
                        prev_img = state.get("previous_image") or ""
                        last_bdir = state.get("last_backup_dir") or ""
                        reason = state.get("manual_intervention_reason") or "previous rollback failed"
                        msg = (
                            f"Automatic updates paused: manual intervention required after "
                            f"failed rollback of v{blocked_ver} ({reason}). "
                            f"Previous image={prev_img}; backup={last_bdir}."
                        )
                        status = self.record_status_and_log(
                            level="ERROR",
                            outcome="manual_intervention_required",
                            message=msg,
                            extra={
                                "manual_intervention_required": True,
                                "blocked_target_version": blocked_ver,
                                "blocked_target_digest": blocked_digest,
                                "previous_image": prev_img,
                                "last_backup_dir": last_bdir,
                            },
                        )
                        return 1, status

                allow_local_build = action == "check" or (
                    action == "run" and self.config.mode == "notify"
                )
                installed = self.resolve_installed_image(
                    allow_local_build=allow_local_build
                )
                try:
                    manifests = self.fetch_release_manifests(
                        installed_version=installed.version
                    )
                except NoStableReleaseError as exc:
                    no_rel_reasons = (
                        ("no_stable_release", "local_build")
                        if installed.local_build
                        else ("no_stable_release",)
                    )
                    no_rel_decision = EligibilityDecision(
                        update_available=False,
                        auto_eligible=False,
                        manual_apply_eligible=False,
                        reasons=no_rel_reasons,
                    )
                    msg = str(exc)
                    if installed.local_build:
                        msg = (
                            f"local_build ({installed.raw_ref}, v{installed.version}): "
                            + msg
                        )
                    status = self.record_status_and_log(
                        level="WARN" if action == "apply" else "INFO",
                        outcome="no_stable_release",
                        message=msg,
                        installed=installed,
                        decision=no_rel_decision,
                    )
                    return (1 if action == "apply" else 0), status

                migration_status: MigrationStatus | None = None
                migration_error: str | None = None
                try:
                    migration_status = self.check_migration_status()
                except MigrationCheckError as exc:
                    migration_error = str(exc)

                manifest, decision = self._select_candidate_manifest(
                    manifests,
                    installed,
                    migration_status,
                    action=action,
                    allow_non_patch=allow_non_patch,
                    target_version=target_version,
                )

                if not decision.update_available:
                    outcome = (
                        "up_to_date"
                        if "up_to_date" in decision.reasons
                        else "target_older_than_current"
                    )
                    if installed.local_build:
                        msg = (
                            f"local_build ({installed.raw_ref}, v{installed.version}) matches "
                            f"latest official release v{manifest.version} (notify-only; official "
                            f"pinned image {OFFICIAL_IMAGE_REPO}:<X.Y.Z> required for auto/apply)."
                            if outcome == "up_to_date"
                            else f"local_build ({installed.raw_ref}, v{installed.version}) is newer than official release v{manifest.version}; refusing downgrade."
                        )
                    else:
                        msg = (
                            f"Already running latest stable release v{installed.version}."
                            if outcome == "up_to_date"
                            else f"Installed version v{installed.version} is newer than release v{manifest.version}; refusing downgrade."
                        )
                    status = self.record_status_and_log(
                        level="INFO",
                        outcome=outcome,
                        message=msg,
                        installed=installed,
                        manifest=manifest,
                        migration_status=migration_status,
                        decision=decision,
                    )
                    return 0, status

                # Check-only or notify/manual mode without explicit apply.
                if action == "check" or (action == "run" and self.config.mode != "auto"):
                    extra = {"migration_check_error": migration_error} if migration_error else None
                    if installed.local_build:
                        msg = (
                            f"local_build ({installed.raw_ref}, v{installed.version}): "
                            f"official stable release v{manifest.version} is available "
                            f"(notify-only; auto/apply require official pinned {OFFICIAL_IMAGE_REPO}:<X.Y.Z>, "
                            f"reasons={','.join(decision.reasons) or 'none'})."
                        )
                    else:
                        msg = (
                            f"Stable release v{manifest.version} is available "
                            f"(current v{installed.version}, auto_eligible={decision.auto_eligible}, "
                            f"reasons={','.join(decision.reasons) or 'none'})."
                        )
                    status = self.record_status_and_log(
                        level="INFO",
                        outcome="update_available",
                        message=msg,
                        installed=installed,
                        manifest=manifest,
                        migration_status=migration_status,
                        decision=decision,
                        extra=extra,
                    )
                    if self.config.mode == "notify" or action == "check":
                        self._maybe_notify(
                            f"Mi Health Link v{manifest.version} available",
                            msg,
                            dedup_key=f"notify:{manifest.version}:{manifest.digest}",
                        )
                    return 0, status

                # Auto mode: strictly require auto_eligible == True (fail-closed!).
                if action == "run" and self.config.mode == "auto":
                    if not decision.auto_eligible or migration_status is None:
                        msg = (
                            f"Release v{manifest.version} detected but NOT eligible for automatic update "
                            f"(reasons={','.join(decision.reasons)}). Manual review/upgrade required."
                        )
                        if manifest.destructive_migration_reasons:
                            msg += (
                                " Incompatible migration details: "
                                + "; ".join(manifest.destructive_migration_reasons)
                            )
                        extra_blocked: dict[str, Any] = {}
                        if migration_error:
                            extra_blocked["migration_check_error"] = migration_error
                        if manifest.destructive_migration_reasons:
                            extra_blocked["destructive_migration_reasons"] = list(
                                manifest.destructive_migration_reasons
                            )
                        status = self.record_status_and_log(
                            level="WARN",
                            outcome="blocked_ineligible",
                            message=msg,
                            installed=installed,
                            manifest=manifest,
                            migration_status=migration_status,
                            decision=decision,
                            extra=extra_blocked or None,
                        )
                        self._maybe_notify(
                            f"Mi Health Link v{manifest.version} requires manual upgrade",
                            msg,
                            dedup_key=f"blocked:{manifest.version}:{','.join(decision.reasons)}",
                        )
                        return 0, status

                    return self._execute_verified_apply(
                        installed, manifest, migration_status, decision
                    )

                # Explicit manual `apply` subcommand.
                if action == "apply":
                    if not decision.manual_apply_eligible or migration_status is None:
                        manual_block_reasons = decision.manual_reasons or decision.reasons
                        manual_decision = EligibilityDecision(
                            update_available=decision.update_available,
                            auto_eligible=decision.auto_eligible,
                            manual_apply_eligible=decision.manual_apply_eligible,
                            reasons=manual_block_reasons,
                            manual_reasons=manual_block_reasons,
                        )
                        msg = (
                            f"Refusing to apply v{manifest.version} (fail-closed): "
                            f"reasons={','.join(manual_block_reasons)}"
                        )
                        if manifest.destructive_migration_reasons:
                            msg += (
                                "; incompatible_migration="
                                + "; ".join(manifest.destructive_migration_reasons)
                            )
                        if migration_error:
                            msg += f"; migration_check_error={self._redact(migration_error)}"
                        extra_apply = (
                            {
                                "destructive_migration_reasons": list(
                                    manifest.destructive_migration_reasons
                                )
                            }
                            if manifest.destructive_migration_reasons
                            else None
                        )
                        status = self.record_status_and_log(
                            level="ERROR",
                            outcome="apply_blocked",
                            message=msg,
                            installed=installed,
                            manifest=manifest,
                            migration_status=migration_status,
                            decision=manual_decision,
                            extra=extra_apply,
                        )
                        return 1, status

                    return self._execute_verified_apply(
                        installed, manifest, migration_status, decision
                    )

                raise UpdaterError(f"Unsupported action: {action!r}")

        except LockHeldError as exc:
            # Do NOT overwrite status.json held by the active updater; fail cleanly.
            err_msg = self._redact(str(exc))
            return 75, {
                "checked_at": utc_now_iso(self.wall_clock()),
                "mode": self.config.mode,
                "outcome": "lock_held",
                "message": err_msg,
            }
        except RuntimeMismatchError as exc:
            status = self.record_status_and_log(
                level="ERROR",
                outcome="blocked_runtime_mismatch",
                message=str(exc),
                extra={"error_type": type(exc).__name__},
            )
            return 1, status
        except UpdaterError as exc:
            status = self.record_status_and_log(
                level="ERROR",
                outcome="error",
                message=str(exc),
                extra={"error_type": type(exc).__name__},
            )
            return 1, status


def _format_human_status(status: Mapping[str, Any]) -> str:
    local_build = bool(status.get("local_build"))
    lines = [
        f"Mode:            {status.get('mode') or 'unknown'}",
        f"Outcome:         {status.get('outcome') or 'unknown'}",
        f"Checked At:      {status.get('checked_at') or 'never'}",
        f"Local Build:     {'true' if local_build else 'false'}",
        f"Current Version: {status.get('current_version') or 'unknown'}",
    ]
    if local_build and status.get("current_image"):
        lines.append(
            f"Current Image:   {status['current_image']} (repo={status.get('current_image_repo') or 'unknown'}, "
            f"source={status.get('current_version_source') or 'unknown'})"
        )
    lines.extend(
        [
            f"Latest Version:  {status.get('latest_version') or 'unknown'}",
            f"Auto Eligible:   {status.get('auto_eligible')}",
        ]
    )
    reasons = status.get("ineligible_reasons")
    if reasons:
        lines.append(f"Reasons:         {', '.join(str(r) for r in reasons)}")
    if status.get("last_backup_dir"):
        lines.append(f"Last Backup:     {status['last_backup_dir']}")
    if status.get("message"):
        lines.append(f"Message:         {status['message']}")
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mi-health-link-update.py",
        description="Host-side Docker Compose auto-updater for Mi Health Link (stdlib only).",
    )
    parser.add_argument(
        "--compose-dir",
        type=Path,
        default=Path.cwd(),
        help="Path to the Mi Health Link Docker Compose directory (default: current directory).",
    )
    parser.add_argument(
        "--compose-file",
        type=Path,
        default=None,
        help="Path to docker-compose.yml (default: <compose-dir>/docker-compose.yml).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Path to .env file (default: <compose-dir>/.env).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Override updater state/log/lock/backup directory.",
    )
    parser.add_argument(
        "--mode",
        choices=("manual", "notify", "auto"),
        default=None,
        help="Override MI_HEALTH_UPDATE_MODE (manual | notify | auto).",
    )
    parser.add_argument(
        "--allow-local-build-notify",
        action="store_true",
        default=None,
        help="Opt-in local-build version detection for read-only notify/check only (never allows auto/apply).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON status output.",
    )

    sub = parser.add_subparsers(dest="command")
    p_run = sub.add_parser("run", help="Run update workflow according to configured mode.")
    p_run.add_argument(
        "--scheduled",
        action="store_true",
        help="Mark invocation as scheduled (systemd timer / cron); no-ops in manual mode.",
    )
    sub.add_parser("check", help="Check official GitHub stable release without applying.")
    sub.add_parser("status", help="Display the latest recorded update status.")
    p_apply = sub.add_parser(
        "apply",
        help="Apply a verified stable release manually (enforces backup, digest, schema, healthcheck, rollback).",
    )
    p_apply.add_argument(
        "--allow-non-patch",
        action="store_true",
        help="Allow manual minor/major upgrade after operator has completed required migrations.",
    )
    p_apply.add_argument(
        "--target-version",
        "--version",
        dest="target_version",
        default=None,
        help="Explicit stable SemVer version (X.Y.Z) to apply.",
    )
    sub.add_parser(
        "backup",
        help="Create and verify a pre-update config + database + /data backup without updating.",
    )
    p_restore = sub.add_parser(
        "restore",
        help="Restore a verified backup (config, database, and /data) to a target deployment.",
    )
    p_restore.add_argument(
        "--backup-dir",
        type=Path,
        required=True,
        help="Path to a verified backup directory containing backup-manifest.json.",
    )
    p_restore.add_argument(
        "--target-compose-dir",
        type=Path,
        default=None,
        help="Optional target directory for restored .env and docker-compose.yml.",
    )
    p_restore.add_argument(
        "--target-data-dir",
        type=Path,
        default=None,
        help="Optional target directory for restored /data files.",
    )
    p_restore.add_argument(
        "--target-data-volume",
        default=None,
        help="Optional target Docker named volume for restored /data files.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    action = args.command or "run"

    try:
        config = load_updater_config(
            args.compose_dir,
            env_file=args.env_file,
            compose_file=args.compose_file,
            state_dir=args.state_dir,
            mode_override=args.mode,
            allow_local_build_notify_override=args.allow_local_build_notify,
        )
    except UpdaterError as exc:
        err = {"outcome": "error", "message": str(exc)}
        if args.json:
            print(json.dumps(err, ensure_ascii=False, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 2

    updater = ComposeUpdater(config)
    rc, status = updater.run(
        action=action,
        scheduled=bool(getattr(args, "scheduled", False)),
        allow_non_patch=bool(getattr(args, "allow_non_patch", False)),
        target_version=getattr(args, "target_version", None),
        backup_dir=getattr(args, "backup_dir", None),
        target_compose_dir=getattr(args, "target_compose_dir", None),
        target_data_dir=getattr(args, "target_data_dir", None),
        target_data_volume=getattr(args, "target_data_volume", None),
    )
    if args.json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        print(_format_human_status(status))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

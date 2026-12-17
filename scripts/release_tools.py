#!/usr/bin/env python3
"""Release engineering, verification, and updater-manifest tooling for mi-health-link.

Standard-library-only CLI used by GitHub Actions workflows and local verification.
"""

from __future__ import annotations

import argparse
import ast
from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from typing import Any

DEFAULT_IMAGE = "ghcr.io/alotofganlan/mi-health-link"
DEFAULT_OWNER = "alotofganlan"
UPDATE_MANIFEST_FILENAME = "mi-health-link-update.json"
UPDATE_MANIFEST_SCHEMA_VERSION = 1
UPDATE_MANIFEST_KEYS = (
    "version",
    "image",
    "digest",
    "auto_update",
    "schema_version",
)
REQUIRED_PLATFORMS: tuple[tuple[str, str], ...] = (
    ("linux", "amd64"),
    ("linux", "arm64"),
)
ALLOWED_INDEX_MEDIA_TYPES = frozenset(
    {
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    }
)
DB_MIGRATION_PREFIXES: tuple[str, ...] = (
    "migrations/",
    "deploy/self-hosted/postgres-init/",
)
DB_MIGRATION_EXACT_PATHS = frozenset(
    {
        "src/mi_health_link/static/postgres_bootstrap.sql",
        "src/mi_health_link/postgres_schema.py",
        "src/mi_health_link/migrate_postgres.py",
    }
)

STABLE_VERSION_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)$"
)
PRERELEASE_VERSION_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)$"
)
HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
IMAGE_REPO_RE = re.compile(
    r"^[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+$"
)
AUTO_UPDATE_MARKER_RE = re.compile(
    r"<!--\s*auto-update\s*:\s*(compatible|manual)\s*-->",
    re.IGNORECASE,
)
DOCKERFILE_VERSION_ARG_RE = re.compile(
    r'^\s*ARG\s+VERSION\s*=\s*"?(?P<version>[^"\s]+)"?\s*$',
    re.MULTILINE,
)
DOCKERFILE_EXTRAS_ARG_RE = re.compile(
    r'^\s*ARG\s+INSTALL_EXTRAS\s*=\s*"?(?P<extras>[^"\s]*)"?\s*$',
    re.MULTILINE,
)
CHANGELOG_HEADING_VERSION_RE = re.compile(
    r"^##\s+(?:\[)?v?(?P<version>(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)(?:\])?(?:\s|$|—|-)"
)


class ReleaseCheckError(ValueError):
    """Raised when a release verification or policy invariant fails."""


@dataclass(frozen=True, order=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: str | None = None

    @property
    def is_stable(self) -> bool:
        return self.prerelease is None

    @property
    def text(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.prerelease}" if self.prerelease else base


def parse_semver(version: str) -> SemVer:
    raw = version.strip()
    match = STABLE_VERSION_RE.match(raw)
    if match:
        return SemVer(
            major=int(match.group("major")),
            minor=int(match.group("minor")),
            patch=int(match.group("patch")),
            prerelease=None,
        )
    pre_match = PRERELEASE_VERSION_RE.match(raw)
    if pre_match:
        return SemVer(
            major=int(pre_match.group("major")),
            minor=int(pre_match.group("minor")),
            patch=int(pre_match.group("patch")),
            prerelease=pre_match.group("prerelease"),
        )
    raise ReleaseCheckError(f"Invalid SemVer version: {version!r}")


def normalize_tag_to_version(tag_or_ref: str) -> str:
    raw = tag_or_ref.strip()
    if raw.startswith("refs/tags/"):
        raw = raw[len("refs/tags/") :]
    if not raw.startswith("v"):
        raise ReleaseCheckError(
            f"Release tag must start with 'v' (e.g. v0.7.0), got: {tag_or_ref!r}"
        )
    return parse_semver(raw[1:]).text


def normalize_image_repo(image: str) -> str:
    normalized = image.strip().lower()
    if "@" in normalized or ":" in normalized.split("/")[-1]:
        raise ReleaseCheckError(
            f"Image repository must not include a tag or digest: {image!r}"
        )
    if not IMAGE_REPO_RE.match(normalized):
        raise ReleaseCheckError(f"Invalid OCI image repository: {image!r}")
    return normalized


def read_pyproject_version(repo_root: Path) -> str:
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        raise ReleaseCheckError(f"Missing pyproject.toml at {pyproject_path}")
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version")
    if not isinstance(version, str):
        raise ReleaseCheckError("Missing string [project].version in pyproject.toml")
    return parse_semver(version).text


def read_package_version(repo_root: Path) -> str:
    init_path = repo_root / "src" / "mi_health_link" / "__init__.py"
    if not init_path.is_file():
        raise ReleaseCheckError(f"Missing package __init__.py at {init_path}")
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    if isinstance(node.value, ast.Constant) and isinstance(
                        node.value.value, str
                    ):
                        return parse_semver(node.value.value).text
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__version__"
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            return parse_semver(node.value.value).text
    raise ReleaseCheckError(
        f"Could not find string __version__ assignment in {init_path}"
    )


def read_dockerfile_version(repo_root: Path) -> str:
    dockerfile_path = repo_root / "Dockerfile"
    if not dockerfile_path.is_file():
        raise ReleaseCheckError(f"Missing Dockerfile at {dockerfile_path}")
    text = dockerfile_path.read_text(encoding="utf-8")
    matches = DOCKERFILE_VERSION_ARG_RE.findall(text)
    if not matches:
        raise ReleaseCheckError("Could not find ARG VERSION in Dockerfile")
    if len(set(matches)) != 1:
        raise ReleaseCheckError(
            f"Conflicting ARG VERSION values in Dockerfile: {matches!r}"
        )
    return parse_semver(matches[0]).text


def extract_changelog_section(changelog_text: str, version: str) -> str | None:
    target = parse_semver(version).text
    lines = changelog_text.splitlines()
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        match = CHANGELOG_HEADING_VERSION_RE.match(line.strip())
        if match and match.group("version") == target:
            start_idx = idx + 1
            break
    if start_idx is None:
        return None
    end_idx = len(lines)
    for idx in range(start_idx, len(lines)):
        if lines[idx].startswith("## "):
            end_idx = idx
            break
    section = "\n".join(lines[start_idx:end_idx]).strip()
    return section


def read_changelog_latest_version(changelog_text: str) -> str | None:
    for line in changelog_text.splitlines():
        if line.startswith("## "):
            match = CHANGELOG_HEADING_VERSION_RE.match(line.strip())
            return match.group("version") if match else None
    return None


def parse_changelog_auto_update_marker(section_text: str) -> str | None:
    markers = [m.lower() for m in AUTO_UPDATE_MARKER_RE.findall(section_text)]
    if not markers:
        return None
    if "manual" in markers:
        return "manual"
    return "compatible"


def verify_dockerfile_hardening(repo_root: Path) -> dict[str, Any]:
    dockerfile_path = repo_root / "Dockerfile"
    if not dockerfile_path.is_file():
        raise ReleaseCheckError(f"Missing Dockerfile at {dockerfile_path}")
    text = dockerfile_path.read_text(encoding="utf-8")
    errors: list[str] = []

    if re.search(r"\|\|\s*true\b", text):
        errors.append(
            "Dockerfile must not use '|| true', which can mask pip/install failures"
        )
    if "set -eu" not in text:
        errors.append("Dockerfile builder RUN must enable 'set -eu'")
    extras_match = DOCKERFILE_EXTRAS_ARG_RE.search(text)
    extras_value = extras_match.group("extras") if extras_match else None
    if extras_value != "menstrual-replay":
        errors.append(
            "Dockerfile ARG INSTALL_EXTRAS must default to 'menstrual-replay' "
            f"(got {extras_value!r})"
        )
    if not re.search(r"^\s*USER\s+10001:10001\s*$", text, re.MULTILINE):
        errors.append("Dockerfile must run as non-root USER 10001:10001")
    if re.search(r"\.apk\b|libmi-algo-menstrual\.so|libsleepquality\.so", text):
        errors.append("Dockerfile must never bundle APK or proprietary .so binaries")
    if re.search(r"^\s*XIAOMI_CREDENTIALS_FILE\s*=", text, re.MULTILINE):
        errors.append(
            "Dockerfile must not set XIAOMI_CREDENTIALS_FILE in ENV (rely on WORKDIR /data & runtime config)"
        )
    if "apt-get upgrade" not in text:
        errors.append("Dockerfile runtime stage must run 'apt-get upgrade' to patch base OS CVEs")

    if errors:
        raise ReleaseCheckError("Dockerfile hardening checks failed: " + "; ".join(errors))
    return {
        "dockerfile_version": read_dockerfile_version(repo_root),
        "default_install_extras": extras_value,
        "non_root_user": "10001:10001",
    }


def verify_version_consistency(
    repo_root: Path,
    *,
    expected_tag: str | None = None,
) -> dict[str, Any]:
    pyproject_version = read_pyproject_version(repo_root)
    package_version = read_package_version(repo_root)
    dockerfile_version = read_dockerfile_version(repo_root)
    changelog_path = repo_root / "CHANGELOG.md"
    if not changelog_path.is_file():
        raise ReleaseCheckError(f"Missing CHANGELOG.md at {changelog_path}")
    changelog_text = changelog_path.read_text(encoding="utf-8")
    changelog_latest = read_changelog_latest_version(changelog_text)
    changelog_section = extract_changelog_section(changelog_text, pyproject_version)

    errors: list[str] = []
    if package_version != pyproject_version:
        errors.append(
            f"src/mi_health_link/__init__.py __version__ ({package_version}) "
            f"!= pyproject.toml version ({pyproject_version})"
        )
    if dockerfile_version != pyproject_version:
        errors.append(
            f"Dockerfile ARG VERSION ({dockerfile_version}) "
            f"!= pyproject.toml version ({pyproject_version})"
        )
    if changelog_latest != pyproject_version:
        errors.append(
            f"CHANGELOG.md latest heading version ({changelog_latest!r}) "
            f"!= pyproject.toml version ({pyproject_version})"
        )
    cleaned_section = AUTO_UPDATE_MARKER_RE.sub("", changelog_section or "").strip()
    if not cleaned_section:
        errors.append(
            f"CHANGELOG.md is missing a non-empty section for version {pyproject_version}"
        )

    tag_version: str | None = None
    if expected_tag:
        tag_version = normalize_tag_to_version(expected_tag)
        if tag_version != pyproject_version:
            errors.append(
                f"Git tag version ({tag_version}) != pyproject.toml version ({pyproject_version})"
            )

    dockerfile_report = verify_dockerfile_hardening(repo_root)

    if errors:
        raise ReleaseCheckError("Version consistency checks failed: " + "; ".join(errors))

    return {
        "version": pyproject_version,
        "pyproject_version": pyproject_version,
        "package_version": package_version,
        "dockerfile_version": dockerfile_version,
        "changelog_latest": changelog_latest,
        "tag_version": tag_version,
        "dockerfile": dockerfile_report,
    }


def classify_ref(
    ref: str,
    sha: str,
    *,
    image: str = DEFAULT_IMAGE,
    repo_version: str | None = None,
    existing_stable_tags: Sequence[str] | None = None,
) -> dict[str, Any]:
    ref_clean = ref.strip()
    sha_clean = sha.strip().lower()
    if not HEX_SHA_RE.match(sha_clean):
        raise ReleaseCheckError(f"Invalid commit SHA: {sha!r}")
    short_sha = sha_clean[:7]
    normalized_image = normalize_image_repo(image)
    candidate_tag = f"sha-{short_sha}"
    base_version = parse_semver(repo_version).text if repo_version else "0.0.0"

    if ref_clean == "refs/heads/main":
        return {
            "ref": ref_clean,
            "sha": sha_clean,
            "short_sha": short_sha,
            "image": normalized_image,
            "channel": "main",
            "is_stable": False,
            "is_prerelease": False,
            "version": base_version,
            "oci_version": f"{base_version}-main.{short_sha}",
            "candidate_tag": candidate_tag,
            "immutable_tag": "",
            "numeric_tags": [],
            "promote_tags": ["main"],
            "update_latest": False,
            "create_github_release": False,
            "should_publish": True,
        }

    if ref_clean.startswith("refs/tags/"):
        tag_version_str = normalize_tag_to_version(ref_clean)
        semver = parse_semver(tag_version_str)
        if semver.is_stable:
            stable_versions: list[SemVer] = []
            for raw_tag in existing_stable_tags or ():
                try:
                    parsed = parse_semver(
                        normalize_tag_to_version(raw_tag)
                        if raw_tag.startswith(("v", "refs/tags/"))
                        else raw_tag
                    )
                except ReleaseCheckError:
                    continue
                if parsed.is_stable:
                    stable_versions.append(parsed)

            has_newer_overall = any(other > semver for other in stable_versions)
            has_newer_in_minor = any(
                other.major == semver.major
                and other.minor == semver.minor
                and other.patch > semver.patch
                for other in stable_versions
            )
            has_newer_in_major = any(
                other.major == semver.major
                and (other.minor, other.patch) > (semver.minor, semver.patch)
                for other in stable_versions
            )

            numeric_tags = [f"{semver.major}.{semver.minor}.{semver.patch}"]
            if not has_newer_in_minor:
                numeric_tags.append(f"{semver.major}.{semver.minor}")
            if semver.major >= 1 and not has_newer_in_major:
                numeric_tags.append(f"{semver.major}")

            update_latest = not has_newer_overall
            promote_tags = [*numeric_tags, "latest"] if update_latest else list(numeric_tags)
            return {
                "ref": ref_clean,
                "sha": sha_clean,
                "short_sha": short_sha,
                "image": normalized_image,
                "channel": "stable",
                "is_stable": True,
                "is_prerelease": False,
                "version": semver.text,
                "oci_version": semver.text,
                "candidate_tag": candidate_tag,
                "immutable_tag": semver.text,
                "numeric_tags": numeric_tags,
                "promote_tags": promote_tags,
                "update_latest": update_latest,
                "create_github_release": True,
                "should_publish": True,
            }
        return {
            "ref": ref_clean,
            "sha": sha_clean,
            "short_sha": short_sha,
            "image": normalized_image,
            "channel": "prerelease",
            "is_stable": False,
            "is_prerelease": True,
            "version": semver.text,
            "oci_version": semver.text,
            "candidate_tag": candidate_tag,
            "immutable_tag": semver.text,
            "numeric_tags": [],
            "promote_tags": [semver.text],
            "update_latest": False,
            "create_github_release": True,
            "should_publish": True,
        }

    if ref_clean.startswith("refs/pull/"):
        channel = "pull_request"
        oci_version = f"{base_version}-pr.{short_sha}"
    else:
        channel = "branch"
        oci_version = f"{base_version}-dev.{short_sha}"

    return {
        "ref": ref_clean,
        "sha": sha_clean,
        "short_sha": short_sha,
        "image": normalized_image,
        "channel": channel,
        "is_stable": False,
        "is_prerelease": False,
        "version": base_version,
        "oci_version": oci_version,
        "candidate_tag": candidate_tag,
        "immutable_tag": "",
        "numeric_tags": [],
        "promote_tags": [],
        "update_latest": False,
        "create_github_release": False,
        "should_publish": False,
    }


def is_db_migration_path(path: str) -> bool:
    normalized = path.replace("\\", "/").lstrip("./")
    if normalized in DB_MIGRATION_EXACT_PATHS:
        return True
    return any(normalized.startswith(prefix) for prefix in DB_MIGRATION_PREFIXES)


def _run_git(repo_root: Path, args: Sequence[str]) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout


def list_all_stable_tags(repo_root: Path) -> list[str]:
    try:
        output = _run_git(repo_root, ["tag", "--list", "v*"])
    except (OSError, subprocess.CalledProcessError):
        return []
    stable_tags: list[str] = []
    for raw_tag in output.splitlines():
        tag = raw_tag.strip()
        if not tag:
            continue
        try:
            semver = parse_semver(normalize_tag_to_version(tag))
        except ReleaseCheckError:
            continue
        if semver.is_stable:
            stable_tags.append(tag)
    return stable_tags


def find_previous_stable_tag(
    repo_root: Path,
    *,
    current_tag: str | None = None,
    target_ref: str = "HEAD",
) -> str | None:
    current_semver: SemVer | None = None
    if current_tag:
        current_semver = parse_semver(normalize_tag_to_version(current_tag))

    try:
        output = _run_git(repo_root, ["tag", "--list", "v*", "--merged", target_ref])
    except (OSError, subprocess.CalledProcessError):
        return None

    candidates: list[tuple[SemVer, str]] = []
    for raw_tag in output.splitlines():
        tag = raw_tag.strip()
        if not tag:
            continue
        try:
            semver = parse_semver(normalize_tag_to_version(tag))
        except ReleaseCheckError:
            continue
        if not semver.is_stable:
            continue
        if current_semver is not None and semver >= current_semver:
            continue
        candidates.append((semver, tag))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[-1][1]


def detect_db_migrations(
    repo_root: Path,
    *,
    current_tag: str | None = None,
    base_ref: str | None = None,
    target_ref: str = "HEAD",
    changed_files: Sequence[str] | None = None,
) -> dict[str, Any]:
    if changed_files is not None:
        has_previous = bool(base_ref)
        migration_files = sorted(
            {path for path in changed_files if is_db_migration_path(path)}
        )
        if not has_previous:
            return {
                "has_previous_release": False,
                "base_ref": None,
                "migration_files": migration_files,
                "has_db_migrations": True,
                "reason": "no_previous_stable_tag",
            }
        return {
            "has_previous_release": True,
            "base_ref": base_ref,
            "migration_files": migration_files,
            "has_db_migrations": bool(migration_files),
            "reason": (
                "database_migrations_detected"
                if migration_files
                else "no_database_migrations_detected"
            ),
        }

    resolved_base = base_ref or find_previous_stable_tag(
        repo_root, current_tag=current_tag, target_ref=target_ref
    )
    if not resolved_base:
        return {
            "has_previous_release": False,
            "base_ref": None,
            "migration_files": [],
            "has_db_migrations": True,
            "reason": "no_previous_stable_tag",
        }

    try:
        diff_output = _run_git(
            repo_root, ["diff", "--name-only", f"{resolved_base}..{target_ref}"]
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ReleaseCheckError(
            f"Failed to compute git diff {resolved_base}..{target_ref}: {exc}"
        ) from exc

    diff_files = [line.strip() for line in diff_output.splitlines() if line.strip()]
    migration_files = sorted(
        {path for path in diff_files if is_db_migration_path(path)}
    )
    return {
        "has_previous_release": True,
        "base_ref": resolved_base,
        "migration_files": migration_files,
        "has_db_migrations": bool(migration_files),
        "reason": (
            "database_migrations_detected"
            if migration_files
            else "no_database_migrations_detected"
        ),
    }


def evaluate_auto_update_policy(
    *,
    version: str,
    changelog_section: str | None,
    marked_compatible: bool,
    migration_report: dict[str, Any],
) -> dict[str, Any]:
    semver = parse_semver(version)
    marker = parse_changelog_auto_update_marker(changelog_section or "")
    migration_files = list(migration_report.get("migration_files") or [])
    has_previous_release = bool(migration_report.get("has_previous_release"))
    has_db_migrations = bool(migration_report.get("has_db_migrations")) or bool(
        migration_files
    )

    if not semver.is_stable:
        return {
            "auto_update": False,
            "reason": "prerelease_version",
            "changelog_marker": marker,
            "marked_compatible": bool(marked_compatible),
            "has_previous_release": has_previous_release,
            "base_ref": migration_report.get("base_ref"),
            "migration_files": migration_files,
        }

    if marker == "manual":
        return {
            "auto_update": False,
            "reason": "explicitly_marked_manual",
            "changelog_marker": marker,
            "marked_compatible": bool(marked_compatible),
            "has_previous_release": has_previous_release,
            "base_ref": migration_report.get("base_ref"),
            "migration_files": migration_files,
        }

    compatible_declared = (marker == "compatible") or bool(marked_compatible)
    if not compatible_declared:
        return {
            "auto_update": False,
            "reason": "default_manual_not_marked_compatible",
            "changelog_marker": marker,
            "marked_compatible": False,
            "has_previous_release": has_previous_release,
            "base_ref": migration_report.get("base_ref"),
            "migration_files": migration_files,
        }

    if not has_previous_release:
        return {
            "auto_update": False,
            "reason": "no_previous_release_baseline",
            "changelog_marker": marker,
            "marked_compatible": True,
            "has_previous_release": False,
            "base_ref": None,
            "migration_files": migration_files,
        }

    if has_db_migrations:
        return {
            "auto_update": False,
            "reason": "database_migrations_detected",
            "changelog_marker": marker,
            "marked_compatible": True,
            "has_previous_release": True,
            "base_ref": migration_report.get("base_ref"),
            "migration_files": migration_files,
        }

    return {
        "auto_update": True,
        "reason": "compatible_and_no_db_migrations",
        "changelog_marker": marker,
        "marked_compatible": True,
        "has_previous_release": True,
        "base_ref": migration_report.get("base_ref"),
        "migration_files": [],
    }


def validate_update_manifest(
    manifest: Any,
    *,
    expected_version: str | None = None,
    expected_image: str | None = None,
    expected_digest: str | None = None,
    expected_auto_update: bool | None = None,
) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise ReleaseCheckError("Update manifest must be a JSON object")

    actual_keys = set(manifest.keys())
    expected_keys = set(UPDATE_MANIFEST_KEYS)
    if actual_keys != expected_keys:
        missing = sorted(expected_keys - actual_keys)
        extra = sorted(actual_keys - expected_keys)
        raise ReleaseCheckError(
            f"Update manifest keys mismatch (missing={missing}, extra={extra})"
        )

    version = manifest["version"]
    image = manifest["image"]
    digest = manifest["digest"]
    auto_update = manifest["auto_update"]
    schema_version = manifest["schema_version"]

    if not isinstance(version, str):
        raise ReleaseCheckError("Update manifest 'version' must be a string")
    parsed_version = parse_semver(version)

    if not isinstance(image, str):
        raise ReleaseCheckError("Update manifest 'image' must be a string")
    normalized_image = normalize_image_repo(image)
    if image != normalized_image:
        raise ReleaseCheckError(
            f"Update manifest 'image' must be normalized lowercase: {image!r}"
        )

    if not isinstance(digest, str) or not DIGEST_RE.match(digest):
        raise ReleaseCheckError(
            f"Update manifest 'digest' must match sha256:<64 hex>, got: {digest!r}"
        )

    if not isinstance(auto_update, bool):
        raise ReleaseCheckError("Update manifest 'auto_update' must be a boolean")

    if isinstance(schema_version, bool) or not isinstance(schema_version, int):
        raise ReleaseCheckError("Update manifest 'schema_version' must be an integer")
    if schema_version != UPDATE_MANIFEST_SCHEMA_VERSION:
        raise ReleaseCheckError(
            f"Unsupported update manifest schema_version: {schema_version!r}"
        )

    if not parsed_version.is_stable and auto_update:
        raise ReleaseCheckError("Prerelease versions must never set auto_update=true")

    if expected_version is not None:
        expected_v = parse_semver(expected_version).text
        if parsed_version.text != expected_v:
            raise ReleaseCheckError(
                f"Manifest version {parsed_version.text!r} != expected {expected_v!r}"
            )

    if expected_image is not None:
        expected_img = normalize_image_repo(expected_image)
        if image != expected_img:
            raise ReleaseCheckError(
                f"Manifest image {image!r} != expected {expected_img!r}"
            )

    if expected_digest is not None and digest != expected_digest:
        raise ReleaseCheckError(
            f"Manifest digest {digest!r} != expected {expected_digest!r}"
        )

    if expected_auto_update is not None and auto_update is not expected_auto_update:
        raise ReleaseCheckError(
            f"Manifest auto_update {auto_update!r} != expected {expected_auto_update!r}"
        )

    return {
        "version": parsed_version.text,
        "image": image,
        "digest": digest,
        "auto_update": auto_update,
        "schema_version": schema_version,
    }


def build_update_manifest(
    *,
    version: str,
    image: str,
    digest: str,
    auto_update: bool = False,
    schema_version: int = UPDATE_MANIFEST_SCHEMA_VERSION,
) -> dict[str, Any]:
    manifest = {
        "version": parse_semver(version).text,
        "image": normalize_image_repo(image),
        "digest": digest.strip(),
        "auto_update": auto_update,
        "schema_version": schema_version,
    }
    return validate_update_manifest(manifest)


def verify_oci_manifest_index(
    raw_json: str,
    *,
    digest: str,
    required_platforms: Sequence[tuple[str, str]] = REQUIRED_PLATFORMS,
    require_attestations: bool = True,
    raw_bytes: bytes | None = None,
) -> dict[str, Any]:
    digest_clean = digest.strip()
    if not DIGEST_RE.match(digest_clean):
        raise ReleaseCheckError(f"Invalid OCI manifest digest: {digest!r}")

    if raw_bytes is not None:
        actual_digest = f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}"
        if actual_digest != digest_clean:
            raise ReleaseCheckError(
                f"Raw OCI manifest bytes digest {actual_digest!r} != expected {digest_clean!r}"
            )

    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ReleaseCheckError(f"Invalid OCI manifest JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise ReleaseCheckError("OCI manifest index must be a JSON object")

    media_type = payload.get("mediaType")
    if media_type is not None and media_type not in ALLOWED_INDEX_MEDIA_TYPES:
        raise ReleaseCheckError(f"Unexpected OCI index mediaType: {media_type!r}")

    manifests = payload.get("manifests")
    if not isinstance(manifests, list) or not manifests:
        raise ReleaseCheckError("OCI image index has no 'manifests' entries")

    platform_digests: dict[tuple[str, str], str] = {}
    attested_reference_digests: set[str] = set()
    attestation_count = 0

    for entry in manifests:
        if not isinstance(entry, dict):
            continue
        entry_digest = entry.get("digest")
        if not isinstance(entry_digest, str) or not DIGEST_RE.match(entry_digest):
            raise ReleaseCheckError(
                f"OCI index descriptor has invalid digest: {entry_digest!r}"
            )
        annotations = entry.get("annotations") or {}
        if (
            isinstance(annotations, dict)
            and annotations.get("vnd.docker.reference.type") == "attestation-manifest"
        ):
            attestation_count += 1
            ref_digest = annotations.get("vnd.docker.reference.digest")
            if isinstance(ref_digest, str) and DIGEST_RE.match(ref_digest):
                attested_reference_digests.add(ref_digest)
            continue
        platform = entry.get("platform") or {}
        if isinstance(platform, dict):
            plat_os = platform.get("os")
            plat_arch = platform.get("architecture")
            if (
                isinstance(plat_os, str)
                and isinstance(plat_arch, str)
                and plat_os != "unknown"
                and plat_arch != "unknown"
            ):
                platform_digests[(plat_os, plat_arch)] = entry_digest

    missing_platforms = [
        f"{plat_os}/{plat_arch}"
        for plat_os, plat_arch in required_platforms
        if (plat_os, plat_arch) not in platform_digests
    ]
    if missing_platforms:
        raise ReleaseCheckError(
            "OCI multi-arch index is missing required platforms: "
            + ", ".join(missing_platforms)
        )

    if require_attestations:
        if attestation_count == 0:
            raise ReleaseCheckError(
                "OCI image index has no BuildKit provenance/SBOM attestation manifests"
            )
        if attested_reference_digests:
            unattested = [
                f"{plat_os}/{plat_arch}"
                for plat_os, plat_arch in required_platforms
                if platform_digests[(plat_os, plat_arch)] not in attested_reference_digests
            ]
            if unattested:
                raise ReleaseCheckError(
                    "OCI image index is missing BuildKit attestation manifests for: "
                    + ", ".join(unattested)
                )

    return {
        "digest": digest_clean,
        "media_type": media_type,
        "platforms": sorted(f"{os_name}/{arch}" for os_name, arch in platform_digests),
        "attestation_manifests": attestation_count,
    }


def _policy_reason_zh(reason: str) -> str:
    mapping = {
        "compatible_and_no_db_migrations": "已显式标记兼容且相对上一稳定版本无数据库迁移变更",
        "default_manual_not_marked_compatible": "默认需人工确认升级（未显式标记自动升级兼容）",
        "explicitly_marked_manual": "版本变更日志已显式标记为需人工确认升级",
        "no_previous_release_baseline": "未找到上一稳定版本基线标签，无法自动证明无数据库迁移变更，默认需人工确认升级",
        "database_migrations_detected": "检测到数据库迁移或 Schema 相关变更，强制关闭自动升级，需人工确认升级",
        "prerelease_version": "预发布版本不允许开启自动升级",
    }
    return mapping.get(reason, reason)


def render_release_notes(
    *,
    version: str,
    changelog_section: str,
    image: str,
    digest: str,
    promoted_tags: Sequence[str],
    manifest: dict[str, Any],
    policy_decision: dict[str, Any],
    manifest_sha256: str | None = None,
    owner: str = DEFAULT_OWNER,
) -> str:
    validated = validate_update_manifest(
        manifest,
        expected_version=version,
        expected_image=image,
        expected_digest=digest,
    )
    cleaned_changelog = AUTO_UPDATE_MARKER_RE.sub("", changelog_section).strip()
    if not cleaned_changelog:
        raise ReleaseCheckError(f"Empty changelog content for version {version}")

    tag_lines = "\n".join(f"- `{validated['image']}:{tag}`" for tag in promoted_tags)
    auto_update_status = "已启用（`true`）" if validated["auto_update"] else "默认关闭，需人工确认（`false`）"
    reason_text = _policy_reason_zh(str(policy_decision.get("reason", "")))
    migration_files = policy_decision.get("migration_files") or []
    migration_note = ""
    if migration_files:
        migration_note = (
            "\n- 检测到的数据库/Schema 变更文件："
            + ", ".join(f"`{path}`" for path in migration_files)
        )
    checksum_line = (
        f"- `{UPDATE_MANIFEST_FILENAME}` SHA-256：`{manifest_sha256}`\n"
        if manifest_sha256
        else ""
    )

    return (
        f"# Mi Health Link v{validated['version']}\n\n"
        f"{cleaned_changelog}\n\n"
        f"## 容器镜像与供应链校验\n\n"
        f"- 不可变摘要（Digest）：`{validated['image']}@{validated['digest']}`\n"
        f"- 支持架构：`linux/amd64`、`linux/arm64`\n"
        f"- 开源 APK 回放依赖：默认发布镜像已预装开源 `unicorn` 与 `pyelftools`（不含任何 APK 或专有 `.so`），"
        f"需要离线回放时仅需只读挂载自备合法 APK 并配置 `MI_HEALTH_MENSTRUAL_APK`。\n"
        f"- 本次提升的镜像标签：\n"
        f"{tag_lines}\n\n"
        f"使用 GitHub CLI 校验镜像构建来源证明（Attestation）：\n\n"
        f"```bash\n"
        f"gh attestation verify oci://{validated['image']}@{validated['digest']} --owner {owner}\n"
        f"```\n\n"
        f"## 升级器清单（`{UPDATE_MANIFEST_FILENAME}`）\n\n"
        f"- 自动升级策略：{auto_update_status}\n"
        f"- 策略判定依据：{reason_text}{migration_note}\n"
        f"{checksum_line}\n"
        f"```json\n"
        f"{json.dumps(validated, indent=2, ensure_ascii=False)}\n"
        f"```\n"
    )


def _write_github_outputs(output_path: Path, values: dict[str, Any]) -> None:
    with output_path.open("a", encoding="utf-8") as fh:
        for key, value in values.items():
            if isinstance(value, bool):
                serialized = "true" if value else "false"
            elif isinstance(value, list):
                serialized = " ".join(str(item) for item in value)
            elif value is None:
                serialized = ""
            else:
                serialized = str(value)
            if "\n" in serialized:
                raise ReleaseCheckError(
                    f"Refusing to write multiline value to GITHUB_OUTPUT key {key!r}"
                )
            fh.write(f"{key}={serialized}\n")


def _cmd_classify_ref(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    repo_version = read_pyproject_version(repo_root)
    existing_tags = list_all_stable_tags(repo_root)
    result = classify_ref(
        args.ref,
        args.sha,
        image=args.image,
        repo_version=repo_version,
        existing_stable_tags=existing_tags,
    )
    if args.github_output:
        _write_github_outputs(
            Path(args.github_output),
            {
                "channel": result["channel"],
                "is_stable": result["is_stable"],
                "is_prerelease": result["is_prerelease"],
                "version": result["version"],
                "oci_version": result["oci_version"],
                "image": result["image"],
                "short_sha": result["short_sha"],
                "candidate_tag": result["candidate_tag"],
                "immutable_tag": result["immutable_tag"],
                "numeric_tags": result["numeric_tags"],
                "promote_tags": result["promote_tags"],
                "update_latest": result["update_latest"],
                "create_github_release": result["create_github_release"],
                "should_publish": result["should_publish"],
            },
        )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _cmd_verify_version(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    result = verify_version_consistency(
        repo_root,
        expected_tag=args.expected_tag,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _cmd_verify_manifest(args: argparse.Namespace) -> int:
    raw_bytes: bytes | None = None
    if args.manifest_file:
        file_bytes = Path(args.manifest_file).read_bytes()
        raw_json = file_bytes.decode("utf-8")
        if args.verify_raw_digest:
            raw_bytes = file_bytes
    else:
        raw_json = sys.stdin.read()
    result = verify_oci_manifest_index(
        raw_json,
        digest=args.digest,
        require_attestations=not args.no_require_attestations,
        raw_bytes=raw_bytes,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _cmd_build_release_assets(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    version_report = verify_version_consistency(
        repo_root, expected_tag=args.expected_tag
    )
    version = version_report["version"]
    changelog_text = (repo_root / "CHANGELOG.md").read_text(encoding="utf-8")
    changelog_section = extract_changelog_section(changelog_text, version)
    if changelog_section is None:
        raise ReleaseCheckError(f"CHANGELOG.md has no section for version {version}")

    current_tag = args.expected_tag or f"v{version}"
    migration_report = detect_db_migrations(
        repo_root,
        current_tag=current_tag,
        base_ref=args.base_ref,
        target_ref=args.target_ref,
    )
    policy = evaluate_auto_update_policy(
        version=version,
        changelog_section=changelog_section,
        marked_compatible=args.mark_compatible,
        migration_report=migration_report,
    )
    manifest = build_update_manifest(
        version=version,
        image=args.image,
        digest=args.digest,
        auto_update=policy["auto_update"],
    )

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / UPDATE_MANIFEST_FILENAME
    manifest_bytes = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    manifest_path.write_bytes(manifest_bytes)
    manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()

    checksum_path = out_dir / f"{UPDATE_MANIFEST_FILENAME}.sha256"
    checksum_path.write_text(
        f"{manifest_sha256}  {UPDATE_MANIFEST_FILENAME}\n",
        encoding="utf-8",
    )

    promoted_tags = args.promote_tags.split() if args.promote_tags else [version]
    notes = render_release_notes(
        version=version,
        changelog_section=changelog_section,
        image=manifest["image"],
        digest=manifest["digest"],
        promoted_tags=promoted_tags,
        manifest=manifest,
        policy_decision=policy,
        manifest_sha256=manifest_sha256,
        owner=args.owner,
    )
    notes_path = out_dir / "release-notes.md"
    notes_path.write_text(notes, encoding="utf-8")

    # Immediately self-verify the written manifest file.
    loaded_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    validate_update_manifest(
        loaded_manifest,
        expected_version=version,
        expected_image=manifest["image"],
        expected_digest=manifest["digest"],
        expected_auto_update=policy["auto_update"],
    )

    summary = {
        "manifest_path": str(manifest_path),
        "checksum_path": str(checksum_path),
        "notes_path": str(notes_path),
        "manifest_sha256": manifest_sha256,
        "manifest": manifest,
        "policy": policy,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def _cmd_verify_update_manifest(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest_file)
    raw = manifest_path.read_text(encoding="utf-8")
    data = json.loads(raw)
    expected_auto_update: bool | None = None
    if args.expected_auto_update is not None:
        expected_auto_update = args.expected_auto_update == "true"
    validated = validate_update_manifest(
        data,
        expected_version=args.expected_version,
        expected_image=args.expected_image,
        expected_digest=args.expected_digest,
        expected_auto_update=expected_auto_update,
    )
    if args.checksum_file:
        expected_line = Path(args.checksum_file).read_text(encoding="utf-8").strip()
        expected_hash = expected_line.split()[0]
        actual_hash = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        if actual_hash != expected_hash:
            raise ReleaseCheckError(
                f"Checksum mismatch for {manifest_path}: {actual_hash} != {expected_hash}"
            )
    print(json.dumps(validated, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Mi Health Link release verification and manifest generator"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_classify = sub.add_parser("classify-ref", help="Classify git ref and tag plan")
    p_classify.add_argument("--repo-root", default=".")
    p_classify.add_argument("--ref", required=True)
    p_classify.add_argument("--sha", required=True)
    p_classify.add_argument("--image", default=DEFAULT_IMAGE)
    p_classify.add_argument("--github-output", default=None)
    p_classify.set_defaults(func=_cmd_classify_ref)

    p_ver = sub.add_parser("verify-version", help="Verify version consistency")
    p_ver.add_argument("--repo-root", default=".")
    p_ver.add_argument("--expected-tag", default=None)
    p_ver.set_defaults(func=_cmd_verify_version)

    p_oci = sub.add_parser(
        "verify-manifest", help="Verify dual-arch OCI manifest index JSON"
    )
    p_oci.add_argument("--digest", required=True)
    p_oci.add_argument("--manifest-file", default=None)
    p_oci.add_argument("--no-require-attestations", action="store_true")
    p_oci.add_argument("--verify-raw-digest", action="store_true")
    p_oci.set_defaults(func=_cmd_verify_manifest)

    p_assets = sub.add_parser(
        "build-release-assets",
        help="Generate mi-health-link-update.json, checksum, and GitHub Release notes",
    )
    p_assets.add_argument("--repo-root", default=".")
    p_assets.add_argument("--image", default=DEFAULT_IMAGE)
    p_assets.add_argument("--digest", required=True)
    p_assets.add_argument("--output-dir", required=True)
    p_assets.add_argument("--expected-tag", default=None)
    p_assets.add_argument("--promote-tags", default="")
    p_assets.add_argument("--base-ref", default=None)
    p_assets.add_argument("--target-ref", default="HEAD")
    p_assets.add_argument("--mark-compatible", action="store_true")
    p_assets.add_argument("--owner", default=DEFAULT_OWNER)
    p_assets.set_defaults(func=_cmd_build_release_assets)

    p_check_manifest = sub.add_parser(
        "verify-update-manifest", help="Validate mi-health-link-update.json"
    )
    p_check_manifest.add_argument("--manifest-file", required=True)
    p_check_manifest.add_argument("--checksum-file", default=None)
    p_check_manifest.add_argument("--expected-version", default=None)
    p_check_manifest.add_argument("--expected-image", default=None)
    p_check_manifest.add_argument("--expected-digest", default=None)
    p_check_manifest.add_argument(
        "--expected-auto-update", choices=("true", "false"), default=None
    )
    p_check_manifest.set_defaults(func=_cmd_verify_update_manifest)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ReleaseCheckError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

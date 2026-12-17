from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib

import pytest


ROOT = Path(__file__).parents[1]
SCRIPT_PATH = ROOT / "scripts" / "release_tools.py"


def _load_release_tools():
    spec = importlib.util.spec_from_file_location("release_tools", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["release_tools"] = module
    spec.loader.exec_module(module)
    return module


rt = _load_release_tools()

SAMPLE_DIGEST = "sha256:" + "a" * 64
SAMPLE_SHA = "6647dda6cce19e3f9f423cd3354ce4f0b7660018"


def _make_fake_repo(
    tmp_path: Path,
    *,
    pyproject_ver: str = "0.7.0",
    init_ver: str = "0.7.0",
    dockerfile_ver: str = "0.7.0",
    dockerfile_extras: str = "menstrual-replay",
    dockerfile_extra_run: str = "",
    changelog_text: str | None = None,
) -> Path:
    (tmp_path / "src" / "mi_health_link").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "mi-health-link"\nversion = "{pyproject_ver}"\n',
        encoding="utf-8",
    )
    (tmp_path / "src" / "mi_health_link" / "__init__.py").write_text(
        f'__all__ = ["__version__"]\n__version__ = "{init_ver}"\n',
        encoding="utf-8",
    )
    (tmp_path / "Dockerfile").write_text(
        f'FROM python:3.12-slim AS builder\n'
        f'ARG INSTALL_EXTRAS="{dockerfile_extras}"\n'
        f'RUN set -eu; python -m venv /opt/venv{dockerfile_extra_run}\n'
        f'FROM python:3.12-slim AS runtime\n'
        f'ARG VERSION="{dockerfile_ver}"\n'
        f'RUN set -eu; apt-get update; apt-get upgrade -y --no-install-recommends\n'
        f'USER 10001:10001\n',
        encoding="utf-8",
    )
    if changelog_text is None:
        changelog_text = (
            "# Changelog\n\n"
            f"## v{pyproject_ver} — 2026-12-15\n\n"
            "<!-- auto-update: manual -->\n\n"
            "- Release notes entry.\n"
        )
    (tmp_path / "CHANGELOG.md").write_text(changelog_text, encoding="utf-8")
    return tmp_path


def _init_git_repo_with_commits(
    repo: Path,
    *,
    prev_tag: str | None,
    changed_files: list[str],
) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=str(repo),
            check=True,
            capture_output=True,
            text=True,
        )

    git("init")
    git("config", "user.email", "release-test@example.invalid")
    git("config", "user.name", "Release Test")
    git("add", ".")
    git("commit", "-m", "initial")
    if prev_tag:
        git("tag", prev_tag)
    for rel_path in changed_files:
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("-- updated\n", encoding="utf-8")
    if changed_files:
        git("add", ".")
        git("commit", "-m", "follow-up changes")


# ---------------------------------------------------------------------------
# Live repository v0.7.0 consistency & optional dependency alignment
# ---------------------------------------------------------------------------


def test_live_repository_version_consistency_for_v0_7_0() -> None:
    report = rt.verify_version_consistency(ROOT, expected_tag="refs/tags/v0.7.0")
    assert report["version"] == "0.7.0"
    assert report["pyproject_version"] == "0.7.0"
    assert report["package_version"] == "0.7.0"
    assert report["dockerfile_version"] == "0.7.0"
    assert report["changelog_latest"] == "0.7.0"
    assert report["tag_version"] == "0.7.0"
    assert report["dockerfile"]["default_install_extras"] == "menstrual-replay"


def test_live_repository_rejects_mismatched_expected_tag() -> None:
    with pytest.raises(rt.ReleaseCheckError, match="Git tag version"):
        rt.verify_version_consistency(ROOT, expected_tag="v0.6.0")


def test_pyproject_optional_replay_dependencies_align_with_dockerfile() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pyproject["project"]["optional-dependencies"]["menstrual-replay"]
    assert any(dep.startswith("unicorn") for dep in extras)
    assert any(dep.startswith("pyelftools") for dep in extras)
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert 'ARG INSTALL_EXTRAS="menstrual-replay"' in dockerfile
    assert "|| true" not in dockerfile
    assert "set -eu" in dockerfile


# ---------------------------------------------------------------------------
# Negative version & Dockerfile hardening checks
# ---------------------------------------------------------------------------


def test_verify_version_fails_on_package_mismatch(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path, pyproject_ver="0.7.0", init_ver="0.6.0")
    with pytest.raises(rt.ReleaseCheckError, match="__version__"):
        rt.verify_version_consistency(repo)


def test_verify_version_fails_on_dockerfile_version_mismatch(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path, pyproject_ver="0.7.0", dockerfile_ver="0.6.0")
    with pytest.raises(rt.ReleaseCheckError, match="Dockerfile ARG VERSION"):
        rt.verify_version_consistency(repo)


def test_verify_version_fails_on_missing_changelog_section(tmp_path: Path) -> None:
    repo = _make_fake_repo(
        tmp_path,
        pyproject_ver="0.7.0",
        changelog_text="# Changelog\n\n## v0.6.0 — 2026-12-01\n\n- Old entry.\n",
    )
    with pytest.raises(rt.ReleaseCheckError, match="CHANGELOG.md"):
        rt.verify_version_consistency(repo)


def test_verify_dockerfile_fails_if_or_true_present(tmp_path: Path) -> None:
    repo = _make_fake_repo(
        tmp_path,
        dockerfile_extra_run="; pip uninstall -y pip wheel || true",
    )
    with pytest.raises(rt.ReleaseCheckError, match=r"\|\| true"):
        rt.verify_dockerfile_hardening(repo)


def test_verify_dockerfile_fails_if_default_extras_missing(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path, dockerfile_extras="")
    with pytest.raises(rt.ReleaseCheckError, match="INSTALL_EXTRAS"):
        rt.verify_dockerfile_hardening(repo)


# ---------------------------------------------------------------------------
# Ref classification & tag promotion policy
# ---------------------------------------------------------------------------


def test_classify_ref_main_publishes_only_main_and_sha() -> None:
    plan = rt.classify_ref(
        "refs/heads/main",
        SAMPLE_SHA,
        image="ghcr.io/ALotOfGanlan/Mi-Health-Link",
        repo_version="0.7.0",
    )
    assert plan["channel"] == "main"
    assert plan["image"] == "ghcr.io/alotofganlan/mi-health-link"
    assert plan["candidate_tag"] == "sha-6647dda"
    assert plan["promote_tags"] == ["main"]
    assert plan["numeric_tags"] == []
    assert plan["update_latest"] is False
    assert plan["create_github_release"] is False
    assert plan["should_publish"] is True
    assert "latest" not in plan["promote_tags"]


def test_classify_ref_stable_v0_7_0_updates_numeric_tags_and_latest_last() -> None:
    plan = rt.classify_ref("refs/tags/v0.7.0", SAMPLE_SHA, repo_version="0.7.0")
    assert plan["channel"] == "stable"
    assert plan["is_stable"] is True
    assert plan["is_prerelease"] is False
    assert plan["version"] == "0.7.0"
    assert plan["oci_version"] == "0.7.0"
    assert plan["candidate_tag"] == "sha-6647dda"
    assert plan["numeric_tags"] == ["0.7.0", "0.7"]
    assert plan["promote_tags"] == ["0.7.0", "0.7", "latest"]
    assert plan["promote_tags"][-1] == "latest"
    assert plan["update_latest"] is True
    assert plan["create_github_release"] is True


def test_classify_ref_stable_v1_2_3_includes_major_tag() -> None:
    plan = rt.classify_ref("refs/tags/v1.2.3", SAMPLE_SHA, repo_version="1.2.3")
    assert plan["numeric_tags"] == ["1.2.3", "1.2", "1"]
    assert plan["promote_tags"] == ["1.2.3", "1.2", "1", "latest"]
    assert plan["update_latest"] is True


def test_classify_ref_prerelease_never_updates_latest_or_numeric_floating_tags() -> None:
    plan = rt.classify_ref("refs/tags/v0.7.0-rc.1", SAMPLE_SHA, repo_version="0.7.0-rc.1")
    assert plan["channel"] == "prerelease"
    assert plan["is_stable"] is False
    assert plan["is_prerelease"] is True
    assert plan["numeric_tags"] == []
    assert plan["promote_tags"] == ["0.7.0-rc.1"]
    assert plan["update_latest"] is False
    assert plan["create_github_release"] is True


def test_classify_ref_pull_request_never_publishes() -> None:
    plan = rt.classify_ref("refs/pull/12/merge", SAMPLE_SHA, repo_version="0.7.0")
    assert plan["channel"] == "pull_request"
    assert plan["should_publish"] is False
    assert plan["promote_tags"] == []
    assert plan["update_latest"] is False


def test_classify_ref_rejects_invalid_tag_name() -> None:
    with pytest.raises(rt.ReleaseCheckError, match="must start with 'v'"):
        rt.classify_ref("refs/tags/release-0.7.0", SAMPLE_SHA)


def test_classify_ref_older_patch_does_not_downgrade_minor_or_latest() -> None:
    plan = rt.classify_ref(
        "refs/tags/v0.7.0",
        SAMPLE_SHA,
        repo_version="0.7.0",
        existing_stable_tags=["v0.7.0", "v0.7.1"],
    )
    assert plan["immutable_tag"] == "0.7.0"
    assert plan["numeric_tags"] == ["0.7.0"]
    assert plan["promote_tags"] == ["0.7.0"]
    assert plan["update_latest"] is False
    assert "0.7" not in plan["promote_tags"]
    assert "latest" not in plan["promote_tags"]


def test_classify_ref_maintenance_minor_updates_minor_but_not_major_or_latest() -> None:
    plan = rt.classify_ref(
        "refs/tags/v1.1.2",
        SAMPLE_SHA,
        repo_version="1.1.2",
        existing_stable_tags=["v1.1.0", "v1.1.2", "v1.2.0"],
    )
    assert plan["immutable_tag"] == "1.1.2"
    assert plan["numeric_tags"] == ["1.1.2", "1.1"]
    assert plan["promote_tags"] == ["1.1.2", "1.1"]
    assert plan["update_latest"] is False
    assert "1" not in plan["promote_tags"]
    assert "latest" not in plan["promote_tags"]


def test_classify_ref_highest_stable_updates_minor_and_latest() -> None:
    plan = rt.classify_ref(
        "refs/tags/v0.7.2",
        SAMPLE_SHA,
        repo_version="0.7.2",
        existing_stable_tags=["v0.7.0", "v0.7.1", "v0.7.2"],
    )
    assert plan["numeric_tags"] == ["0.7.2", "0.7"]
    assert plan["promote_tags"] == ["0.7.2", "0.7", "latest"]
    assert plan["update_latest"] is True


# ---------------------------------------------------------------------------
# Auto-update policy & DB migration detection (fail-closed)
# ---------------------------------------------------------------------------


def test_auto_update_defaults_to_false_even_without_migrations() -> None:
    decision = rt.evaluate_auto_update_policy(
        version="0.7.1",
        changelog_section="- Bugfix only.",
        marked_compatible=False,
        migration_report={
            "has_previous_release": True,
            "base_ref": "v0.7.0",
            "migration_files": [],
            "has_db_migrations": False,
        },
    )
    assert decision["auto_update"] is False
    assert decision["reason"] == "default_manual_not_marked_compatible"


def test_auto_update_enabled_only_when_marked_compatible_and_no_db_migrations(
    tmp_path: Path,
) -> None:
    repo = _make_fake_repo(
        tmp_path,
        pyproject_ver="0.7.1",
        init_ver="0.7.1",
        dockerfile_ver="0.7.1",
        changelog_text=(
            "# Changelog\n\n"
            "## v0.7.1 — 2026-12-20\n\n"
            "<!-- auto-update: compatible -->\n\n"
            "- Pure bugfix with zero schema changes.\n"
        ),
    )
    _init_git_repo_with_commits(
        repo,
        prev_tag="v0.7.0",
        changed_files=["src/mi_health_link/cli.py", "tests/test_cli_defaults.py"],
    )
    migrations = rt.detect_db_migrations(repo, current_tag="v0.7.1")
    assert migrations["has_previous_release"] is True
    assert migrations["base_ref"] == "v0.7.0"
    assert migrations["has_db_migrations"] is False
    assert migrations["migration_files"] == []

    section = rt.extract_changelog_section(
        (repo / "CHANGELOG.md").read_text(encoding="utf-8"), "0.7.1"
    )
    decision = rt.evaluate_auto_update_policy(
        version="0.7.1",
        changelog_section=section,
        marked_compatible=False,
        migration_report=migrations,
    )
    assert decision["auto_update"] is True
    assert decision["reason"] == "compatible_and_no_db_migrations"


@pytest.mark.parametrize(
    "migration_path",
    [
        "migrations/20261220_add_index.sql",
        "src/mi_health_link/static/postgres_bootstrap.sql",
        "src/mi_health_link/postgres_schema.py",
        "src/mi_health_link/migrate_postgres.py",
        "deploy/self-hosted/postgres-init/03_grants.sh",
    ],
)
def test_auto_update_forced_false_when_db_migration_present(
    tmp_path: Path, migration_path: str
) -> None:
    repo = _make_fake_repo(
        tmp_path,
        pyproject_ver="0.7.1",
        init_ver="0.7.1",
        dockerfile_ver="0.7.1",
        changelog_text=(
            "# Changelog\n\n"
            "## v0.7.1 — 2026-12-20\n\n"
            "<!-- auto-update: compatible -->\n\n"
            "- Marked compatible, but includes a DB change.\n"
        ),
    )
    _init_git_repo_with_commits(repo, prev_tag="v0.7.0", changed_files=[migration_path])
    migrations = rt.detect_db_migrations(repo, current_tag="v0.7.1")
    assert migrations["has_db_migrations"] is True
    assert migration_path in migrations["migration_files"]

    decision = rt.evaluate_auto_update_policy(
        version="0.7.1",
        changelog_section="<!-- auto-update: compatible -->\n- Change",
        marked_compatible=True,
        migration_report=migrations,
    )
    assert decision["auto_update"] is False
    assert decision["reason"] == "database_migrations_detected"


def test_auto_update_forced_false_without_previous_stable_tag(tmp_path: Path) -> None:
    repo = _make_fake_repo(tmp_path)
    _init_git_repo_with_commits(repo, prev_tag=None, changed_files=["src/mi_health_link/cli.py"])
    migrations = rt.detect_db_migrations(repo, current_tag="v0.7.0")
    assert migrations["has_previous_release"] is False
    assert migrations["has_db_migrations"] is True

    decision = rt.evaluate_auto_update_policy(
        version="0.7.0",
        changelog_section="<!-- auto-update: compatible -->\n- First release",
        marked_compatible=True,
        migration_report=migrations,
    )
    assert decision["auto_update"] is False
    assert decision["reason"] == "no_previous_release_baseline"


def test_explicit_manual_marker_overrides_cli_mark_compatible() -> None:
    decision = rt.evaluate_auto_update_policy(
        version="0.7.1",
        changelog_section="<!-- auto-update: manual -->\n- Breaking config change.",
        marked_compatible=True,
        migration_report={
            "has_previous_release": True,
            "base_ref": "v0.7.0",
            "migration_files": [],
            "has_db_migrations": False,
        },
    )
    assert decision["auto_update"] is False
    assert decision["reason"] == "explicitly_marked_manual"


# ---------------------------------------------------------------------------
# Updater manifest (mi-health-link-update.json) & OCI dual-arch verification
# ---------------------------------------------------------------------------


def test_build_and_validate_update_manifest_exact_schema() -> None:
    manifest = rt.build_update_manifest(
        version="0.7.0",
        image="ghcr.io/alotofganlan/mi-health-link",
        digest=SAMPLE_DIGEST,
        auto_update=False,
    )
    assert list(manifest.keys()) == [
        "version",
        "image",
        "digest",
        "auto_update",
        "schema_version",
    ]
    assert manifest == {
        "version": "0.7.0",
        "image": "ghcr.io/alotofganlan/mi-health-link",
        "digest": SAMPLE_DIGEST,
        "auto_update": False,
        "schema_version": 1,
    }
    assert type(manifest["schema_version"]) is int
    assert type(manifest["auto_update"]) is bool


@pytest.mark.parametrize(
    "bad_manifest,pattern",
    [
        (
            {
                "version": "0.7.0",
                "image": "ghcr.io/alotofganlan/mi-health-link:0.7.0",
                "digest": SAMPLE_DIGEST,
                "auto_update": False,
                "schema_version": 1,
            },
            "must not include a tag",
        ),
        (
            {
                "version": "0.7.0",
                "image": "ghcr.io/alotofganlan/mi-health-link",
                "digest": "sha256:not-a-digest",
                "auto_update": False,
                "schema_version": 1,
            },
            "digest",
        ),
        (
            {
                "version": "0.7.0",
                "image": "ghcr.io/alotofganlan/mi-health-link",
                "digest": SAMPLE_DIGEST,
                "auto_update": False,
                "schema_version": True,
            },
            "schema_version",
        ),
        (
            {
                "version": "0.7.0",
                "image": "ghcr.io/alotofganlan/mi-health-link",
                "digest": SAMPLE_DIGEST,
                "auto_update": False,
                "schema_version": 1,
                "extra": "nope",
            },
            "keys mismatch",
        ),
        (
            {
                "version": "0.7.0-rc.1",
                "image": "ghcr.io/alotofganlan/mi-health-link",
                "digest": SAMPLE_DIGEST,
                "auto_update": True,
                "schema_version": 1,
            },
            "Prerelease",
        ),
    ],
)
def test_validate_update_manifest_rejects_invalid_payloads(
    bad_manifest: dict, pattern: str
) -> None:
    with pytest.raises(rt.ReleaseCheckError, match=pattern):
        rt.validate_update_manifest(bad_manifest)


def test_verify_oci_manifest_index_requires_both_architectures_and_attestations() -> None:
    valid_index = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "digest": "sha256:" + "1" * 64,
                    "platform": {"os": "linux", "architecture": "amd64"},
                },
                {
                    "digest": "sha256:" + "2" * 64,
                    "platform": {"os": "linux", "architecture": "arm64"},
                },
                {
                    "digest": "sha256:" + "3" * 64,
                    "platform": {"os": "unknown", "architecture": "unknown"},
                    "annotations": {
                        "vnd.docker.reference.type": "attestation-manifest",
                        "vnd.docker.reference.digest": "sha256:" + "1" * 64,
                    },
                },
                {
                    "digest": "sha256:" + "4" * 64,
                    "platform": {"os": "unknown", "architecture": "unknown"},
                    "annotations": {
                        "vnd.docker.reference.type": "attestation-manifest",
                        "vnd.docker.reference.digest": "sha256:" + "2" * 64,
                    },
                },
            ],
        }
    )
    import hashlib

    raw_bytes = valid_index.encode("utf-8")
    raw_digest = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    verified = rt.verify_oci_manifest_index(
        valid_index, digest=raw_digest, raw_bytes=raw_bytes
    )
    assert verified["platforms"] == ["linux/amd64", "linux/arm64"]
    assert verified["attestation_manifests"] == 2

    with pytest.raises(rt.ReleaseCheckError, match="Raw OCI manifest bytes digest"):
        rt.verify_oci_manifest_index(
            valid_index, digest=SAMPLE_DIGEST, raw_bytes=raw_bytes
        )

    missing_arm64_attest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "digest": "sha256:" + "1" * 64,
                    "platform": {"os": "linux", "architecture": "amd64"},
                },
                {
                    "digest": "sha256:" + "2" * 64,
                    "platform": {"os": "linux", "architecture": "arm64"},
                },
                {
                    "digest": "sha256:" + "3" * 64,
                    "platform": {"os": "unknown", "architecture": "unknown"},
                    "annotations": {
                        "vnd.docker.reference.type": "attestation-manifest",
                        "vnd.docker.reference.digest": "sha256:" + "1" * 64,
                    },
                },
            ],
        }
    )
    with pytest.raises(rt.ReleaseCheckError, match="linux/arm64"):
        rt.verify_oci_manifest_index(missing_arm64_attest, digest=SAMPLE_DIGEST)

    missing_arm64 = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "digest": "sha256:" + "1" * 64,
                    "platform": {"os": "linux", "architecture": "amd64"},
                },
                {
                    "digest": "sha256:" + "3" * 64,
                    "platform": {"os": "unknown", "architecture": "unknown"},
                    "annotations": {
                        "vnd.docker.reference.type": "attestation-manifest"
                    },
                },
            ],
        }
    )
    with pytest.raises(rt.ReleaseCheckError, match="linux/arm64"):
        rt.verify_oci_manifest_index(missing_arm64, digest=SAMPLE_DIGEST)

    missing_attest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "digest": "sha256:" + "1" * 64,
                    "platform": {"os": "linux", "architecture": "amd64"},
                },
                {
                    "digest": "sha256:" + "2" * 64,
                    "platform": {"os": "linux", "architecture": "arm64"},
                },
            ],
        }
    )
    with pytest.raises(rt.ReleaseCheckError, match="attestation"):
        rt.verify_oci_manifest_index(missing_attest, digest=SAMPLE_DIGEST)


def test_cli_build_and_verify_release_assets_end_to_end(tmp_path: Path) -> None:
    out_dir = tmp_path / "release"
    build_rc = rt.main(
        [
            "build-release-assets",
            "--repo-root",
            str(ROOT),
            "--image",
            "ghcr.io/alotofganlan/mi-health-link",
            "--digest",
            SAMPLE_DIGEST,
            "--expected-tag",
            "refs/tags/v0.7.0",
            "--promote-tags",
            "0.7.0 0.7 latest",
            "--output-dir",
            str(out_dir),
        ]
    )
    assert build_rc == 0

    manifest_path = out_dir / "mi-health-link-update.json"
    checksum_path = out_dir / "mi-health-link-update.json.sha256"
    notes_path = out_dir / "release-notes.md"
    assert manifest_path.is_file()
    assert checksum_path.is_file()
    assert notes_path.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest == {
        "version": "0.7.0",
        "image": "ghcr.io/alotofganlan/mi-health-link",
        "digest": SAMPLE_DIGEST,
        "auto_update": False,
        "schema_version": 1,
    }

    verify_rc = rt.main(
        [
            "verify-update-manifest",
            "--manifest-file",
            str(manifest_path),
            "--checksum-file",
            str(checksum_path),
            "--expected-version",
            "0.7.0",
            "--expected-image",
            "ghcr.io/alotofganlan/mi-health-link",
            "--expected-digest",
            SAMPLE_DIGEST,
            "--expected-auto-update",
            "false",
        ]
    )
    assert verify_rc == 0

    notes = notes_path.read_text(encoding="utf-8")
    assert "# Mi Health Link v0.7.0" in notes
    assert f"ghcr.io/alotofganlan/mi-health-link@{SAMPLE_DIGEST}" in notes
    assert "gh attestation verify" in notes
    assert "mi-health-link-update.json" in notes
    assert "默认关闭，需人工确认" in notes
    assert "<!-- auto-update:" not in notes

    # Tampering with the manifest must fail checksum verification
    manifest_path.write_text(
        manifest_path.read_text(encoding="utf-8") + " ", encoding="utf-8"
    )
    assert (
        rt.main(
            [
                "verify-update-manifest",
                "--manifest-file",
                str(manifest_path),
                "--checksum-file",
                str(checksum_path),
            ]
        )
        == 1
    )


# ---------------------------------------------------------------------------
# Workflow structural & safety invariants
# ---------------------------------------------------------------------------


def test_workflows_enforce_gated_release_dual_arch_attestation_and_security() -> None:
    ci_wf = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    docker_wf = (ROOT / ".github" / "workflows" / "docker.yml").read_text(
        encoding="utf-8"
    )

    # Security scanning present in both CI and Docker workflows
    for wf in (ci_wf, docker_wf):
        assert "aquasecurity/trivy-action@v0.36.0" in wf
        assert "pip-audit" in wf
        assert "bandit -r src scripts" in wf
        assert "scripts/release_tools.py verify-version" in wf

    # Docker workflow separates candidate push (sha only) from tag promotion
    assert "publish-candidate:" in docker_wf
    assert "promote-and-release:" in docker_wf
    assert "needs: [prepare, test, security-scan, build-and-smoke]" in docker_wf
    assert "needs: [prepare, publish-candidate]" in docker_wf
    assert (
        "tags: ${{ needs.prepare.outputs.image }}:${{ needs.prepare.outputs.candidate_tag }}"
        in docker_wf
    )

    # Dual-arch, SBOM, provenance, and attestation preserved
    assert "platforms: linux/amd64,linux/arm64" in docker_wf
    assert "provenance: mode=max" in docker_wf
    assert "sbom: true" in docker_wf
    assert "actions/attest-build-provenance@v2" in docker_wf
    assert "scripts/release_tools.py verify-manifest" in docker_wf

    # Digest-preserving promotion, immutable fixed-tag guard & latest promoted strictly last
    assert "docker buildx imagetools create --prefer-index=false" in docker_wf
    assert "--format '{{.Manifest.Digest}}'" in docker_wf
    assert "--verify-raw-digest" in docker_wf
    assert "refusing to overwrite immutable tag" in docker_wf
    assert 'LATEST_FLAG="--latest=false"' in docker_wf
    latest_step_idx = docker_wf.index("Promote latest tag last")
    release_step_idx = docker_wf.index("Publish GitHub Release")
    assert latest_step_idx > release_step_idx
    assert (
        "if: needs.prepare.outputs.is_stable == 'true' && needs.prepare.outputs.update_latest == 'true'"
        in docker_wf
    )

    # Image build installs open-source replay deps and smoke test verifies no APK/.so
    assert "INSTALL_EXTRAS=menstrual-replay" in docker_wf
    assert "unicorn.Uc(unicorn.UC_ARCH_ARM64, unicorn.UC_MODE_ARM)" in docker_wf
    assert "mi-health-link-update.json" in docker_wf

    # No custom secrets anywhere
    assert "secrets." not in ci_wf
    docker_secrets = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", docker_wf))
    assert docker_secrets <= {"GITHUB_TOKEN"}

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import sys
import tarfile
from typing import Any, Mapping, Sequence

import pytest


ROOT = Path(__file__).resolve().parents[1]
UPDATER_PATH = ROOT / "deploy" / "mi-health-link-update.py"


def _load_updater_module():
    spec = importlib.util.spec_from_file_location("mi_health_link_updater", UPDATER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


updater_mod = _load_updater_module()

DIGEST_OLD = "sha256:" + "a" * 64
DIGEST_NEW = "sha256:" + "b" * 64
IMG_ID_OLD = "sha256:" + "1" * 64
IMG_ID_NEW = "sha256:" + "2" * 64
IMG_ID_DRIFT = "sha256:" + "9" * 64


def _make_release_and_manifest(
    *,
    tag: str = "v0.7.1",
    version: str = "0.7.1",
    image: str = updater_mod.OFFICIAL_IMAGE_REPO,
    digest: str = DIGEST_NEW,
    auto_update: Any = True,
    schema_version: Any = 1,
    draft: bool = False,
    prerelease: bool = False,
    asset_name: str = updater_mod.OFFICIAL_MANIFEST_ASSET_NAME,
    asset_url: str | None = None,
    extra_manifest: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bytes]:
    resolved_url = (
        asset_url
        if asset_url is not None
        else f"{updater_mod.OFFICIAL_ASSET_URL_PREFIX}{tag}/{asset_name}"
    )
    release = {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "html_url": f"https://github.com/alotofganlan/mi-health-link/releases/tag/{tag}",
        "published_at": "2026-12-15T00:00:00Z",
        "assets": [
            {
                "name": asset_name,
                "browser_download_url": resolved_url,
            }
        ],
    }
    manifest: dict[str, Any] = {
        "version": version,
        "image": image,
        "digest": digest,
        "auto_update": auto_update,
        "schema_version": schema_version,
    }
    if extra_manifest:
        manifest.update(extra_manifest)
    return release, json.dumps(manifest).encode("utf-8")


class FakeRuntime:
    """Synthetic Docker + PostgreSQL command harness for deterministic happy/failure tests."""

    def __init__(
        self,
        *,
        db_mode: str = "compose",
        pin_ref: str = f"{updater_mod.OFFICIAL_IMAGE_REPO}:0.7.0",
        pin_digest: str | None = None,
        mcp_image_id: str = IMG_ID_OLD,
        sync_image_id: str = IMG_ID_OLD,
        mcp_config_image: str | None = None,
        sync_config_image: str | None = None,
        mcp_status: str = "running",
        sync_status: str = "running",
        post_mcp_health: str = "healthy",
        post_sync_health: str = "healthy",
        rollback_mcp_health: str = "healthy",
        rollback_sync_health: str = "healthy",
        pull_rc: int = 0,
        pulled_repo_digest: str | None = None,
        pulled_oci_version: str | None = "0.7.1",
        pulled_schema_label: str | None = "1",
        up_rc_on_deploy: int = 0,
        pg_dump_rc: int = 0,
        pg_dump_payload: bytes = b"PGDMP\x01\x0e\x00synthetic-pg-dump",
        pg_restore_rc: int = 0,
        pg_restore_stdout: str = "; Archive created\n1; 1259 TABLE public health_records postgres\n",
        psql_probe_result: str = "bootstrap_only\n",
        schema_migrations_cols: str = "schema_version,applied\n",
        schema_migrations_version: str = "1\n",
        schema_migrations_pending: str = "0\n",
        pin_image_present: bool = True,
        pin_oci_version: str | None = "0.7.0",
        new_image_migration_json: dict[str, Any] | None = None,
        new_image_migration_rc: int = 0,
        pg_dump_stderr: str = "",
        data_volume_name: str | None = "mi-health-link_mi_health_data",
        mcp_mounts: list[dict[str, Any]] | None = None,
        sync_mounts: list[dict[str, Any]] | None = None,
        volume_files: dict[str, bytes] | None = None,
        stop_rc: int = 0,
    ) -> None:
        self.db_mode = db_mode
        self.pin_ref = pin_ref
        self.pin_digest = pin_digest
        self.pin_image_present = pin_image_present
        self.pin_oci_version = pin_oci_version
        self.mcp_image_id = mcp_image_id
        self.sync_image_id = sync_image_id
        self.mcp_config_image = mcp_config_image if mcp_config_image is not None else pin_ref
        self.sync_config_image = sync_config_image if sync_config_image is not None else pin_ref
        self.mcp_status = mcp_status
        self.sync_status = sync_status
        self.mcp_health = "healthy"
        self.sync_health = "healthy"
        self.post_mcp_health = post_mcp_health
        self.post_sync_health = post_sync_health
        self.rollback_mcp_health = rollback_mcp_health
        self.rollback_sync_health = rollback_sync_health
        self.pull_rc = pull_rc
        self.pulled_repo_digest = pulled_repo_digest
        self.pulled_oci_version = pulled_oci_version
        self.pulled_schema_label = pulled_schema_label
        self.up_rc_on_deploy = up_rc_on_deploy
        self.pg_dump_rc = pg_dump_rc
        self.pg_dump_payload = pg_dump_payload
        self.pg_restore_rc = pg_restore_rc
        self.pg_restore_stdout = pg_restore_stdout
        self.psql_probe_result = psql_probe_result
        self.schema_migrations_cols = schema_migrations_cols
        self.schema_migrations_version = schema_migrations_version
        self.schema_migrations_pending = schema_migrations_pending
        self.new_image_migration_json = new_image_migration_json
        self.new_image_migration_rc = new_image_migration_rc
        self.pg_dump_stderr = pg_dump_stderr
        self.data_volume_name = data_volume_name
        default_mounts = (
            [
                {
                    "Type": "volume",
                    "Name": data_volume_name,
                    "Source": f"/var/lib/docker/volumes/{data_volume_name}/_data",
                    "Destination": "/data",
                    "RW": True,
                }
            ]
            if data_volume_name
            else []
        )
        self.mcp_mounts = default_mounts if mcp_mounts is None else list(mcp_mounts)
        self.sync_mounts = default_mounts if sync_mounts is None else list(sync_mounts)
        self.volume_files: dict[str, bytes] = (
            dict(volume_files)
            if volume_files is not None
            else {
                "xiaomi-credentials.json": b'{"user_id":"synth","pass_token":"tok"}\n',
                "state/sync-state.json": b'{"cursor":"v1"}\n',
            }
        )
        self.stop_rc = stop_rc

        self.commands: list[tuple[list[str], dict[str, str] | None]] = []
        self.pulled_refs: set[str] = set()
        self.up_count = 0
        self.stop_count = 0

    def run_cmd(
        self,
        cmd: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        input_bytes: bytes | None = None,
        stdout_path: Path | None = None,
        timeout: int = 300,
    ):
        argv = list(cmd)
        self.commands.append((argv, dict(env) if env else None))

        # External migration check command (if executed via custom script).
        if argv[0] == "fake-migration-check":
            return updater_mod.CommandResult(0, json.dumps({"schema_version": 1, "pending_migrations": [], "migration_required": False}), "")

        # Host pg_dump for external Postgres.
        if os.path.basename(argv[0]) == "pg_dump":
            if self.pg_dump_rc != 0:
                return updater_mod.CommandResult(self.pg_dump_rc, "", self.pg_dump_stderr or "pg_dump error")
            out_idx = argv.index("-f") + 1
            Path(argv[out_idx]).write_bytes(self.pg_dump_payload)
            return updater_mod.CommandResult(0, "", "")

        # Host pg_restore for verification.
        if os.path.basename(argv[0]) == "pg_restore":
            return updater_mod.CommandResult(self.pg_restore_rc, self.pg_restore_stdout, "" if self.pg_restore_rc == 0 else "corrupt archive")

        # Host psql for external Postgres schema inspection.
        if os.path.basename(argv[0]) == "psql":
            sql = argv[-1]
            return self._handle_psql(sql)

        # Docker commands.
        if argv[0] == "docker" and len(argv) >= 2:
            if argv[1] == "pull":
                ref = argv[2]
                if self.pull_rc != 0:
                    return updater_mod.CommandResult(self.pull_rc, "", "pull failed")
                self.pulled_refs.add(ref)
                return updater_mod.CommandResult(0, f"Pulled {ref}\n", "")

            if argv[1] == "image" and argv[2] == "inspect":
                ref = argv[3]
                if ref in {self.pin_ref, IMG_ID_OLD}:
                    if not self.pin_image_present:
                        return updater_mod.CommandResult(1, "", "No such image")
                    repo_digests = (
                        [f"{updater_mod.OFFICIAL_IMAGE_REPO}@{self.pin_digest}"]
                        if self.pin_digest
                        else []
                    )
                    pin_labels: dict[str, str] = {}
                    if self.pin_oci_version is not None:
                        pin_labels["org.opencontainers.image.version"] = self.pin_oci_version
                    return updater_mod.CommandResult(
                        0,
                        json.dumps([{"Id": IMG_ID_OLD, "RepoDigests": repo_digests, "Config": {"Labels": pin_labels}}]),
                        "",
                    )
                if ref in self.pulled_refs:
                    repo_digest = (
                        self.pulled_repo_digest
                        if self.pulled_repo_digest is not None
                        else f"{updater_mod.OFFICIAL_IMAGE_REPO}@{DIGEST_NEW}"
                    )
                    labels: dict[str, str] = {}
                    if self.pulled_oci_version is not None:
                        labels["org.opencontainers.image.version"] = self.pulled_oci_version
                    if self.pulled_schema_label is not None:
                        labels["io.mi-health-link.schema-version"] = self.pulled_schema_label
                    return updater_mod.CommandResult(
                        0,
                        json.dumps([{"Id": IMG_ID_NEW, "RepoDigests": [repo_digest], "Config": {"Labels": labels}}]),
                        "",
                    )
                return updater_mod.CommandResult(1, "", "No such image")

            if argv[1] == "inspect":
                cid = argv[2]
                if cid == "cid-mcp":
                    return updater_mod.CommandResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "Id": "cid-mcp",
                                    "Image": self.mcp_image_id,
                                    "Config": {"Image": self.mcp_config_image},
                                    "Mounts": self.mcp_mounts,
                                    "State": {
                                        "Status": self.mcp_status,
                                        "Health": {"Status": self.mcp_health},
                                    },
                                }
                            ]
                        ),
                        "",
                    )
                if cid == "cid-sync":
                    return updater_mod.CommandResult(
                        0,
                        json.dumps(
                            [
                                {
                                    "Id": "cid-sync",
                                    "Image": self.sync_image_id,
                                    "Config": {"Image": self.sync_config_image},
                                    "Mounts": self.sync_mounts,
                                    "State": {
                                        "Status": self.sync_status,
                                        "Health": {"Status": self.sync_health},
                                    },
                                }
                            ]
                        ),
                        "",
                    )
                return updater_mod.CommandResult(1, "", "no such container")

            if argv[1] == "run":
                # Ephemeral hardened Compose named-volume /data backup & restore helper.
                assert "--pull" in argv and "never" in argv
                assert "--network" in argv and "none" in argv
                assert "--user" in argv and "10001:10001" in argv
                mount_idx = argv.index("--mount") + 1
                mount_spec = argv[mount_idx]
                assert "type=volume," in mount_spec and "target=/data" in mount_spec
                if "readonly" in mount_spec:
                    assert stdout_path is not None
                    buf = io.BytesIO()
                    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                        for rel, raw in sorted(self.volume_files.items()):
                            info = tarfile.TarInfo(name=rel)
                            info.size = len(raw)
                            info.mode = 0o600
                            tf.addfile(info, io.BytesIO(raw))
                    stdout_path.write_bytes(buf.getvalue())
                    return updater_mod.CommandResult(0, "", "")
                assert input_bytes is not None
                restored: dict[str, bytes] = {}
                hashes: dict[str, str] = {}
                with tarfile.open(fileobj=io.BytesIO(input_bytes), mode="r:gz") as tf:
                    for member in tf.getmembers():
                        if member.isfile():
                            fh = tf.extractfile(member)
                            assert fh is not None
                            raw = fh.read()
                            restored[member.name] = raw
                            hashes[member.name] = hashlib.sha256(raw).hexdigest()
                self.volume_files = restored
                return updater_mod.CommandResult(0, json.dumps(hashes, sort_keys=True), "")

            if argv[1] == "compose":
                # Strip `-f <file> --env-file <env>` to inspect subcommand.
                sub_idx = argv.index("--env-file") + 2
                env_file = Path(argv[sub_idx - 1])
                sub = argv[sub_idx:]

                if sub[:2] == ["ps", "-q"]:
                    svc = sub[2]
                    if svc == "postgres":
                        return updater_mod.CommandResult(
                            0, "cid-postgres\n" if self.db_mode == "compose" else "", ""
                        )
                    if svc == "mcp":
                        return updater_mod.CommandResult(
                            0, "cid-mcp\n" if self.mcp_status != "missing" else "", ""
                        )
                    if svc == "sync":
                        return updater_mod.CommandResult(
                            0, "cid-sync\n" if self.sync_status != "missing" else "", ""
                        )

                if sub[:3] == ["exec", "-T", "postgres"]:
                    joined = " ".join(sub[3:])
                    if "pg_dump" in joined:
                        if self.pg_dump_rc != 0:
                            return updater_mod.CommandResult(self.pg_dump_rc, "", self.pg_dump_stderr or "pg_dump failed")
                        assert stdout_path is not None
                        stdout_path.write_bytes(self.pg_dump_payload)
                        return updater_mod.CommandResult(0, "", "")
                    if "pg_restore" in joined:
                        return updater_mod.CommandResult(self.pg_restore_rc, self.pg_restore_stdout, "" if self.pg_restore_rc == 0 else "bad dump")
                    if "psql" in joined:
                        return self._handle_psql(sub[-1])

                if sub[0] == "run":
                    payload = self.new_image_migration_json or {
                        "schema_version": 1,
                        "pending_migrations": [],
                        "migration_required": False,
                    }
                    return updater_mod.CommandResult(
                        self.new_image_migration_rc,
                        json.dumps(payload),
                        "" if self.new_image_migration_rc == 0 else "migration probe failed",
                    )

                if sub[:2] == ["config", "--format"]:
                    return updater_mod.CommandResult(0, json.dumps({"services": {}, "volumes": {}}), "")

                if sub[0] == "stop":
                    assert "postgres" not in sub
                    assert "keycloak" not in sub
                    assert "keycloak-db" not in sub
                    self.stop_count += 1
                    if self.stop_rc != 0:
                        return updater_mod.CommandResult(self.stop_rc, "", "compose stop failed")
                    return updater_mod.CommandResult(0, "stopped mcp sync\n", "")

                if sub[0] == "up":
                    # Enforce that ONLY mcp and sync are ever touched!
                    assert "postgres" not in sub
                    assert "keycloak" not in sub
                    assert "keycloak-db" not in sub
                    assert "--no-deps" in sub
                    assert "--no-build" in sub
                    assert "--pull" in sub and "never" in sub

                    self.up_count += 1
                    is_rollback = "--force-recreate" in sub
                    if not is_rollback and self.up_rc_on_deploy != 0:
                        return updater_mod.CommandResult(self.up_rc_on_deploy, "", "compose up failed")

                    env_map = updater_mod.parse_env_file(env_file)
                    active_ref = env_map.get("MI_HEALTH_IMAGE", self.pin_ref)
                    if active_ref == self.pin_ref:
                        self.mcp_image_id = IMG_ID_OLD
                        self.sync_image_id = IMG_ID_OLD
                        self.mcp_config_image = active_ref
                        self.sync_config_image = active_ref
                        self.mcp_health = self.rollback_mcp_health
                        self.sync_health = self.rollback_sync_health
                    else:
                        self.mcp_image_id = IMG_ID_NEW
                        self.sync_image_id = IMG_ID_NEW
                        self.mcp_config_image = active_ref
                        self.sync_config_image = active_ref
                        self.mcp_health = self.post_mcp_health
                        self.sync_health = self.post_sync_health
                    return updater_mod.CommandResult(0, "started mcp sync\n", "")

        raise AssertionError(f"Unexpected command: {argv}")

    def _handle_psql(self, sql: str):
        if "to_regclass" in sql:
            return updater_mod.CommandResult(0, self.psql_probe_result, "")
        if "information_schema.columns" in sql:
            return updater_mod.CommandResult(0, self.schema_migrations_cols, "")
        if "COUNT(*)" in sql:
            return updater_mod.CommandResult(0, self.schema_migrations_pending, "")
        if "MAX(" in sql:
            return updater_mod.CommandResult(0, self.schema_migrations_version, "")
        return updater_mod.CommandResult(0, "", "")


def _setup_workspace(
    tmp_path: Path,
    *,
    env_lines: list[str] | None = None,
) -> tuple[Path, Path, Path]:
    compose_dir = tmp_path / "stack"
    compose_dir.mkdir(parents=True, exist_ok=True)
    compose_file = compose_dir / "docker-compose.yml"
    compose_file.write_text(
        "services:\n  mcp:\n    image: ${MI_HEALTH_IMAGE:-ghcr.io/alotofganlan/mi-health-link:0.7.0}\n",
        encoding="utf-8",
    )
    env_file = compose_dir / ".env"
    default_lines = [
        "# synthetic stack config",
        "STORAGE_BACKEND=postgres",
        "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
        "MI_HEALTH_UPDATE_MODE=notify",
        "MI_HEALTH_SCHEMA_VERSION=1",
        "POSTGRES_ADMIN_PASSWORD=SuperSecretAdminPass!",
        "POSTGRES_APP_PASSWORD=SuperSecretAppPass!",
    ]
    env_file.write_text("\n".join(env_lines or default_lines) + "\n", encoding="utf-8")
    env_file.chmod(0o600)
    return compose_dir, compose_file, env_file


def _make_http_stub(release_payload: dict[str, Any], manifest_bytes: bytes):
    release_raw = json.dumps(release_payload).encode("utf-8")

    def http_get(url: str, headers: Mapping[str, str], max_bytes: int) -> bytes:
        if url == updater_mod.OFFICIAL_RELEASES_LATEST_URL:
            return release_raw
        return manifest_bytes

    return http_get


def test_parse_pinned_image_rejects_floating_and_untrusted_repos() -> None:
    good = updater_mod.parse_pinned_image("ghcr.io/alotofganlan/mi-health-link:0.7.0")
    assert str(good.version) == "0.7.0"
    assert good.digest is None

    good_digest = updater_mod.parse_pinned_image(
        f"ghcr.io/alotofganlan/mi-health-link:0.7.0@{DIGEST_OLD}"
    )
    assert str(good_digest.version) == "0.7.0"
    assert good_digest.digest == DIGEST_OLD

    for bad in (
        "",
        "ghcr.io/alotofganlan/mi-health-link:latest",
        "ghcr.io/alotofganlan/mi-health-link:main",
        "ghcr.io/alotofganlan/mi-health-link:0.7",
        "ghcr.io/other-owner/mi-health-link:0.7.0",
        "docker.io/alotofganlan/mi-health-link:0.7.0",
        "ghcr.io/alotofganlan/mi-health-link:0.7.0@sha256:short",
        f"ghcr.io/alotofganlan/mi-health-link@{DIGEST_OLD}",
    ):
        with pytest.raises(updater_mod.PinnedVersionError):
            updater_mod.parse_pinned_image(bad)


def test_manifest_validation_enforces_tag_image_digest_and_types() -> None:
    rel, raw = _make_release_and_manifest()
    parsed = updater_mod.parse_and_validate_manifest(rel, raw)
    assert str(parsed.version) == "0.7.1"
    assert parsed.auto_update is True
    assert parsed.schema_version == 1

    # Tag vs version mismatch.
    rel_bad_tag, raw_bad_tag = _make_release_and_manifest(tag="v0.7.2", version="0.7.1")
    with pytest.raises(updater_mod.ManifestValidationError):
        updater_mod.parse_and_validate_manifest(rel_bad_tag, raw_bad_tag)

    # Draft / prerelease rejected.
    for kw in ({"draft": True}, {"prerelease": True}):
        r, b = _make_release_and_manifest(**kw)
        with pytest.raises(updater_mod.ManifestValidationError):
            updater_mod.parse_and_validate_manifest(r, b)

    # Untrusted image, bad digest, bool-as-int schema_version, string auto_update.
    for kw in (
        {"image": "ghcr.io/attacker/mi-health-link"},
        {"digest": "sha256:ZZZZ"},
        {"auto_update": "true"},
        {"schema_version": True},
        {"schema_version": 0},
        {"extra_manifest": {"requires_migration": "yes"}},
    ):
        r, b = _make_release_and_manifest(**kw)
        with pytest.raises(updater_mod.ManifestValidationError):
            updater_mod.parse_and_validate_manifest(r, b)

    # Untrusted asset download URL rejected.
    rel_evil_asset, _ = _make_release_and_manifest(
        asset_url="https://evil.example/mi-health-link-update.json"
    )
    with pytest.raises(updater_mod.ManifestValidationError):
        updater_mod.find_official_manifest_asset_url(rel_evil_asset)

    # Disallowed scheme/host in default_http_get rejected fail-closed.
    with pytest.raises(updater_mod.ManifestValidationError):
        updater_mod.default_http_get("http://api.github.com/repos/alotofganlan/mi-health-link/releases/latest", {}, 1024)
    with pytest.raises(updater_mod.ManifestValidationError):
        updater_mod.default_http_get("https://evil.example/manifest.json", {}, 1024)


def test_first_check_handles_latest_release_404_distinctly_from_other_errors(
    tmp_path: Path,
) -> None:
    compose_dir, _, _ = _setup_workspace(tmp_path)
    cfg = updater_mod.load_updater_config(compose_dir)
    rt = FakeRuntime()

    def http_404_latest(url: str, headers: Mapping[str, str], max_bytes: int) -> bytes:
        raise updater_mod.HttpStatusError(404, "GitHub HTTP error 404", url=url)

    upd = updater_mod.ComposeUpdater(cfg, run_cmd=rt.run_cmd, http_get=http_404_latest)

    # Scheduled check/run returns explicit `no_stable_release` with exit 0.
    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 0
    assert status["outcome"] == "no_stable_release"
    assert status["update_available"] is False
    assert status["ineligible_reasons"] == ["no_stable_release"]
    assert "no_stable_release" in upd.log_path.read_text(encoding="utf-8")

    # Explicit `apply` returns exit 1 with `no_stable_release`.
    rc_apply, status_apply = upd.run(action="apply")
    assert rc_apply == 1
    assert status_apply["outcome"] == "no_stable_release"

    # Other HTTP error (e.g. 500 or 403 rate limit) MUST return `error` and exit 1.
    def http_500_latest(url: str, headers: Mapping[str, str], max_bytes: int) -> bytes:
        raise updater_mod.HttpStatusError(500, "GitHub HTTP error 500", url=url)

    upd_err = updater_mod.ComposeUpdater(cfg, run_cmd=rt.run_cmd, http_get=http_500_latest)
    rc_err, st_err = upd_err.run(action="run", scheduled=True)
    assert rc_err == 1
    assert st_err["outcome"] == "error"

    # Asset 404 (release exists, asset download 404) MUST be `error`, NOT `no_stable_release`!
    rel, _ = _make_release_and_manifest()

    def http_asset_404(url: str, headers: Mapping[str, str], max_bytes: int) -> bytes:
        if url == updater_mod.OFFICIAL_RELEASES_LATEST_URL:
            return json.dumps(rel).encode("utf-8")
        raise updater_mod.HttpStatusError(404, "GitHub HTTP error 404 on asset", url=url)

    upd_asset_404 = updater_mod.ComposeUpdater(cfg, run_cmd=rt.run_cmd, http_get=http_asset_404)
    rc_a404, st_a404 = upd_asset_404.run(action="run", scheduled=True)
    assert rc_a404 == 1
    assert st_a404["outcome"] == "error"


def test_modes_manual_and_default_notify_never_mutate_containers(tmp_path: Path) -> None:
    compose_dir, _, env_file = _setup_workspace(tmp_path)
    original_env = env_file.read_text(encoding="utf-8")
    rel, manifest_bytes = _make_release_and_manifest(tag="v0.7.1", version="0.7.1", auto_update=True)
    rt = FakeRuntime()
    notified: list[tuple[str, str]] = []

    # Default mode is notify.
    cfg_notify = updater_mod.load_updater_config(compose_dir)
    assert cfg_notify.mode == "notify"
    cfg_notify = updater_mod.UpdaterConfig(**{**cfg_notify.__dict__, "ntfy_url": "https://ntfy.example/topic"})

    upd = updater_mod.ComposeUpdater(
        cfg_notify,
        run_cmd=rt.run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
        send_ntfy=lambda url, tok, title, msg: notified.append((title, msg)),
    )
    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 0
    assert status["outcome"] == "update_available"
    assert status["auto_eligible"] is True
    assert env_file.read_text(encoding="utf-8") == original_env
    assert rt.up_count == 0
    assert len(notified) == 1
    assert upd.status_path.is_file()
    assert upd.log_path.is_file()

    # Manual mode with --scheduled skips GitHub completely.
    called_http = False

    def fail_if_called(url: str, headers: Mapping[str, str], max_bytes: int) -> bytes:
        nonlocal called_http
        called_http = True
        raise AssertionError("HTTP must not be called in scheduled manual mode")

    cfg_manual = updater_mod.load_updater_config(compose_dir, mode_override="manual")
    upd_manual = updater_mod.ComposeUpdater(cfg_manual, run_cmd=rt.run_cmd, http_get=fail_if_called)
    rc_m, st_m = upd_manual.run(action="run", scheduled=True)
    assert rc_m == 0
    assert st_m["outcome"] == "skipped_manual"
    assert called_http is False


def test_auto_mode_happy_path_updates_only_mcp_and_sync_and_verifies_backups(
    tmp_path: Path,
) -> None:
    compose_dir, _, env_file = _setup_workspace(
        tmp_path,
        env_lines=[
            "# keep comment",
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
            "MI_HEALTH_UPDATE_BACKUP_KEEP=2",
            "POSTGRES_ADMIN_PASSWORD=SuperSecretAdminPass!",
            "POSTGRES_APP_PASSWORD=SuperSecretAppPass!",
        ],
    )
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime(db_mode="compose")
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=rt.run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
        http_health_check=lambda port, timeout: (True, "ok"),
        sleep_fn=lambda _: None,
    )

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 0, status
    assert status["outcome"] == "updated"
    assert status["current_version"] == "0.7.1"
    assert status["rollback_performed"] is False

    # .env pinned with exact digest, preserving comments and 0600 permissions.
    updated_env = env_file.read_text(encoding="utf-8")
    assert "# keep comment" in updated_env
    assert f"MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.1@{DIGEST_NEW}" in updated_env
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    # Backup directory & manifest verified with strict permissions.
    backup_dir = Path(status["last_backup_dir"])
    assert backup_dir.is_dir()
    assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700
    assert (backup_dir / "db.dump").is_file()
    assert stat.S_IMODE((backup_dir / "db.dump").stat().st_mode) == 0o600
    bmanifest = json.loads((backup_dir / "backup-manifest.json").read_text(encoding="utf-8"))
    assert bmanifest["files"][".env"]["sha256"]
    assert bmanifest["files"]["db.dump"]["toc_entries"] == 1

    # Secrets never leak into status.json or update.log.
    combined_logs = upd.status_path.read_text(encoding="utf-8") + upd.log_path.read_text(encoding="utf-8")
    assert "SuperSecretAdminPass!" not in combined_logs
    assert "SuperSecretAppPass!" not in combined_logs


@pytest.mark.parametrize(
    "case_name,manifest_kw,expected_reason",
    [
        ("auto_update_false", {"tag": "v0.7.1", "version": "0.7.1", "auto_update": False}, "auto_update_disabled_in_manifest"),
        ("minor_jump", {"tag": "v0.8.0", "version": "0.8.0", "auto_update": True}, "non_patch_release"),
        ("major_jump", {"tag": "v1.0.0", "version": "1.0.0", "auto_update": True}, "non_patch_release"),
        ("schema_bump", {"tag": "v0.7.1", "version": "0.7.1", "auto_update": True, "schema_version": 2}, "schema_version_mismatch"),
        ("manifest_requires_migration", {"tag": "v0.7.1", "version": "0.7.1", "auto_update": True, "extra_manifest": {"requires_migration": True}}, "migration_required_by_manifest"),
    ],
)
def test_auto_mode_blocks_ineligible_releases(
    tmp_path: Path,
    case_name: str,
    manifest_kw: dict[str, Any],
    expected_reason: str,
) -> None:
    compose_dir, _, env_file = _setup_workspace(
        tmp_path,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    orig_env = env_file.read_text(encoding="utf-8")
    rel, manifest_bytes = _make_release_and_manifest(**manifest_kw)
    rt = FakeRuntime()
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=rt.run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
    )
    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 0, case_name
    assert status["outcome"] == "blocked_ineligible", case_name
    assert expected_reason in status["ineligible_reasons"], case_name
    assert env_file.read_text(encoding="utf-8") == orig_env
    assert rt.up_count == 0


def test_auto_mode_blocks_when_running_services_drift_from_each_other_or_pin(
    tmp_path: Path,
) -> None:
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    cases = [
        ("mcp_sync_different_images", FakeRuntime(mcp_image_id=IMG_ID_OLD, sync_image_id=IMG_ID_DRIFT)),
        ("both_drifted_from_pin", FakeRuntime(mcp_image_id=IMG_ID_DRIFT, sync_image_id=IMG_ID_DRIFT)),
        ("config_image_drift", FakeRuntime(mcp_config_image="ghcr.io/alotofganlan/mi-health-link:latest")),
        ("sync_stopped", FakeRuntime(sync_status="exited")),
        ("pin_missing_locally", FakeRuntime(pin_image_present=False)),
    ]

    for idx, (label, rt) in enumerate(cases):
        case_dir = tmp_path / f"case_{idx}_{label}"
        case_dir.mkdir()
        compose_dir, _, env_file = _setup_workspace(
            case_dir,
            env_lines=[
                "STORAGE_BACKEND=postgres",
                "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
                "MI_HEALTH_UPDATE_MODE=auto",
                "MI_HEALTH_SCHEMA_VERSION=1",
            ],
        )
        orig_env = env_file.read_text(encoding="utf-8")
        cfg = updater_mod.load_updater_config(compose_dir)
        upd = updater_mod.ComposeUpdater(
            cfg,
            run_cmd=rt.run_cmd,
            http_get=_make_http_stub(rel, manifest_bytes),
        )
        rc, status = upd.run(action="run", scheduled=True)
        assert rc == 1, label
        assert status["outcome"] == "blocked_runtime_mismatch", label
        assert env_file.read_text(encoding="utf-8") == orig_env, label
        assert rt.up_count == 0, label


def test_pending_migrations_via_hook_and_new_image_probe_block_update(
    tmp_path: Path,
) -> None:
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )

    # 1. Host migration checker reports pending migration.
    compose_dir, _, env_file = _setup_workspace(
        tmp_path / "host_hook",
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_MIGRATION_CHECK_CMD=check-mig --json",
        ],
    )
    rt = FakeRuntime()

    def run_pending(cmd, **kwargs):
        if cmd[0] == "check-mig":
            return updater_mod.CommandResult(
                0,
                json.dumps({"schema_version": 1, "pending_migrations": ["20261215_add_col.sql"], "migration_required": True}),
                "",
            )
        return rt.run_cmd(cmd, **kwargs)

    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(cfg, run_cmd=run_pending, http_get=_make_http_stub(rel, manifest_bytes))
    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 0
    assert status["outcome"] == "blocked_ineligible"
    assert "pending_migrations" in status["ineligible_reasons"]
    assert rt.up_count == 0

    # 2. New-image migration probe reports pending migration AFTER pull, BEFORE touching .env/services.
    compose_dir2, _, env_file2 = _setup_workspace(
        tmp_path / "img_probe",
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
            "MI_HEALTH_IMAGE_MIGRATION_CHECK_CMD=db-status --json",
        ],
    )
    orig_env2 = env_file2.read_text(encoding="utf-8")
    rt2 = FakeRuntime(
        new_image_migration_json={
            "schema_version": 1,
            "pending_migrations": ["20261215_pending.sql"],
            "migration_required": True,
        }
    )
    cfg2 = updater_mod.load_updater_config(compose_dir2)
    upd2 = updater_mod.ComposeUpdater(cfg2, run_cmd=rt2.run_cmd, http_get=_make_http_stub(rel, manifest_bytes))
    rc2, status2 = upd2.run(action="run", scheduled=True)
    assert rc2 == 1
    assert status2["outcome"] == "error"
    assert env_file2.read_text(encoding="utf-8") == orig_env2
    assert rt2.up_count == 0


def test_concurrency_lock_blocks_second_updater(tmp_path: Path) -> None:
    compose_dir, _, _ = _setup_workspace(tmp_path)
    cfg = updater_mod.load_updater_config(compose_dir)
    rt = FakeRuntime()
    upd = updater_mod.ComposeUpdater(cfg, run_cmd=rt.run_cmd)

    with updater_mod.UpdaterLock(upd.lock_path):
        rc, status = upd.run(action="check")
        assert rc == 75
        assert status["outcome"] == "lock_held"


def test_external_byo_postgres_backup_passes_credentials_only_via_env_not_argv(
    tmp_path: Path,
) -> None:
    compose_dir, _, env_file = _setup_workspace(
        tmp_path,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "DATABASE_URL=postgresql://ext_app:ExtSecretPass99!@host.docker.internal:5432/mi_health_link?sslmode=require",
            "MI_HEALTH_BACKUP_DATABASE_URL=postgresql://ext_backup:BackupSecretPass88!@127.0.0.1:5432/mi_health_link?sslmode=require",
            "MI_HEALTH_RESTORE_DATABASE_URL=postgresql://ext_owner:RestoreSecretPass77!@127.0.0.1:5432/mi_health_link?sslmode=require",
            "MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=dedicated",
            "MI_HEALTH_DB_MODE=external",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime(db_mode="external")
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=rt.run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
        http_health_check=lambda port, timeout: (True, "ok"),
        which=lambda name: f"/usr/bin/{name}",
        sleep_fn=lambda _: None,
    )

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 0, status
    assert status["outcome"] == "updated"

    # Verify pg_dump & psql received credentials ONLY in env, NEVER in argv!
    pg_dump_calls = [(argv, env) for argv, env in rt.commands if os.path.basename(argv[0]) == "pg_dump"]
    assert len(pg_dump_calls) == 1
    argv, env = pg_dump_calls[0]
    assert "BackupSecretPass88!" not in " ".join(argv)
    assert "ExtSecretPass99!" not in " ".join(argv)
    assert env is not None
    assert env["PGHOST"] == "127.0.0.1"
    assert env["PGUSER"] == "ext_backup"
    assert env["PGPASSWORD"] == "BackupSecretPass88!"
    assert env["PGSSLMODE"] == "require"
    assert env["PGDATABASE"] == "mi_health_link"

    # Never ran compose exec postgres.
    assert not any("exec" in argv and "postgres" in argv for argv, _ in rt.commands)


@pytest.mark.parametrize(
    "label,rt_kwargs",
    [
        ("pg_dump_failed", {"pg_dump_rc": 1, "pg_dump_stderr": "fatal: postgresql://u:SuperSecretAppPass!@db:5432/mi"}),
        ("corrupt_dump_magic", {"pg_dump_payload": b"NOT_A_PG_DUMP"}),
        ("pg_restore_list_failed", {"pg_restore_rc": 1}),
        ("empty_toc", {"pg_restore_stdout": "; only comment\n"}),
        ("pull_failed", {"pull_rc": 1}),
        ("digest_mismatch", {"pulled_repo_digest": f"{updater_mod.OFFICIAL_IMAGE_REPO}@{'sha256:' + 'f' * 64}"}),
        ("oci_version_mismatch", {"pulled_oci_version": "0.7.99"}),
        ("oci_schema_mismatch", {"pulled_schema_label": "2"}),
    ],
)
def test_pre_deploy_failure_branches_abort_before_mutating_env_or_services(
    tmp_path: Path,
    label: str,
    rt_kwargs: dict[str, Any],
) -> None:
    compose_dir, _, env_file = _setup_workspace(
        tmp_path / label,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
            "POSTGRES_APP_PASSWORD=SuperSecretAppPass!",
        ],
    )
    orig_env = env_file.read_text(encoding="utf-8")
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime(**rt_kwargs)
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=rt.run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
    )

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1, label
    assert status["outcome"] == "error", label
    assert env_file.read_text(encoding="utf-8") == orig_env, label
    assert rt.up_count == 0, label
    assert "SuperSecretAppPass!" not in upd.log_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "label,rt_kwargs,http_ok_after,expected_outcome",
    [
        ("sync_unhealthy_triggers_rollback", {"post_sync_health": "unhealthy"}, True, "rolled_back"),
        ("mcp_unhealthy_triggers_rollback", {"post_mcp_health": "unhealthy"}, True, "rolled_back"),
        ("mcp_http_probe_fails_triggers_rollback", {}, False, "rolled_back"),
        ("compose_up_fails_triggers_rollback", {"up_rc_on_deploy": 1}, True, "rolled_back"),
        ("rollback_also_unhealthy_reports_rollback_failed", {"post_sync_health": "unhealthy", "rollback_sync_health": "unhealthy"}, True, "rollback_failed"),
    ],
)
def test_post_deploy_failure_triggers_full_config_and_service_rollback(
    tmp_path: Path,
    label: str,
    rt_kwargs: dict[str, Any],
    http_ok_after: bool,
    expected_outcome: str,
) -> None:
    compose_dir, _, env_file = _setup_workspace(
        tmp_path / label,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
            "MI_HEALTH_UPDATE_HEALTH_TIMEOUT_SECONDS=6",
        ],
    )
    orig_env = env_file.read_text(encoding="utf-8")
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime(**rt_kwargs)
    cfg = updater_mod.load_updater_config(compose_dir)

    clock_state = {"t": 0.0}

    def fake_clock() -> float:
        return clock_state["t"]

    def fake_sleep(dt: float) -> None:
        clock_state["t"] += dt

    def fake_http_health(port: int, timeout: float) -> tuple[bool, str]:
        # Succeed during rollback (when running old image), fail on new image if http_ok_after is False.
        if rt.mcp_image_id == IMG_ID_OLD:
            return True, "ok"
        return (True, "ok") if http_ok_after else (False, "HTTP 503")

    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=rt.run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
        http_health_check=fake_http_health,
        sleep_fn=fake_sleep,
        clock_fn=fake_clock,
    )

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1, label
    assert status["outcome"] == expected_outcome, label
    assert status["rollback_performed"] is True, label
    assert status["rollback_succeeded"] is (expected_outcome == "rolled_back"), label

    # Original .env MUST be restored byte-for-byte!
    assert env_file.read_text(encoding="utf-8") == orig_env, label

    # Services MUST be back on original image ID!
    assert rt.mcp_image_id == IMG_ID_OLD, label
    assert rt.sync_image_id == IMG_ID_OLD, label

    # Verified DB backup MUST remain preserved intact on disk (never overwritten/deleted).
    backup_dir = Path(status["last_backup_dir"])
    assert (backup_dir / "db.dump").is_file()
    assert (backup_dir / ".env").read_text(encoding="utf-8") == orig_env


def test_real_http_client_handles_404_500_and_blocks_untrusted_redirect() -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/latest-404":
                body = b'{"message":"Not Found"}'
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/latest-500":
                body = b'{"message":"Internal Server Error"}'
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/redirect-evil":
                self.send_response(302)
                self.send_header("Location", "https://evil.example/manifest.json")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        hosts = frozenset({"127.0.0.1"})
        with pytest.raises(updater_mod.HttpStatusError) as exc404:
            updater_mod.default_http_get(
                f"http://127.0.0.1:{port}/latest-404",
                {},
                4096,
                allowed_hosts=hosts,
                allow_http=True,
            )
        assert exc404.value.status_code == 404

        with pytest.raises(updater_mod.HttpStatusError) as exc500:
            updater_mod.default_http_get(
                f"http://127.0.0.1:{port}/latest-500",
                {},
                4096,
                allowed_hosts=hosts,
                allow_http=True,
            )
        assert exc500.value.status_code == 500

        with pytest.raises(updater_mod.ManifestValidationError):
            updater_mod.default_http_get(
                f"http://127.0.0.1:{port}/redirect-evil",
                {},
                4096,
                allowed_hosts=hosts,
                allow_http=True,
            )
    finally:
        server.shutdown()
        server.server_close()


def test_schema_migrations_table_pending_and_manual_apply_allow_non_patch(
    tmp_path: Path,
) -> None:
    # 1. Built-in schema_migrations table with unapplied rows blocks update.
    compose_dir, _, _ = _setup_workspace(
        tmp_path / "pending_tbl",
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
        ],
    )
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime(
        psql_probe_result="schema_migrations\n",
        schema_migrations_cols="schema_version,applied\n",
        schema_migrations_version="1\n",
        schema_migrations_pending="2\n",
    )
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg, run_cmd=rt.run_cmd, http_get=_make_http_stub(rel, manifest_bytes)
    )
    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 0
    assert status["outcome"] == "blocked_ineligible"
    assert "pending_migrations" in status["ineligible_reasons"]

    # 2. Manual `apply` blocks minor jump unless `--allow-non-patch` is passed AND schema matches.
    compose_dir2, _, env_file2 = _setup_workspace(
        tmp_path / "manual_minor",
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=manual",
            "MI_HEALTH_SCHEMA_VERSION=2",
        ],
    )
    rel_minor, manifest_minor = _make_release_and_manifest(
        tag="v0.8.0", version="0.8.0", digest=DIGEST_NEW, auto_update=False, schema_version=2
    )
    rt2 = FakeRuntime(pulled_oci_version="0.8.0", pulled_schema_label="2")
    cfg2 = updater_mod.load_updater_config(compose_dir2)
    upd2 = updater_mod.ComposeUpdater(
        cfg2,
        run_cmd=rt2.run_cmd,
        http_get=_make_http_stub(rel_minor, manifest_minor),
        http_health_check=lambda port, timeout: (True, "ok"),
        sleep_fn=lambda _: None,
    )
    rc_blk, st_blk = upd2.run(action="apply", allow_non_patch=False)
    assert rc_blk == 1
    assert st_blk["outcome"] == "apply_blocked"

    rc_ok, st_ok = upd2.run(action="apply", allow_non_patch=True)
    assert rc_ok == 0, st_ok
    assert st_ok["outcome"] == "updated"
    assert f"MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.8.0@{DIGEST_NEW}" in env_file2.read_text(encoding="utf-8")


def test_cli_status_and_invalid_mode_fail_closed(tmp_path: Path) -> None:
    import subprocess

    compose_dir, _, env_file = _setup_workspace(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(UPDATER_PATH), "--compose-dir", str(compose_dir), "--json", "status"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["outcome"] == "never_checked"
    assert payload["mode"] == "notify"

    env_file.write_text("MI_HEALTH_UPDATE_MODE=invalid_mode\n", encoding="utf-8")
    proc_bad = subprocess.run(
        [sys.executable, str(UPDATER_PATH), "--compose-dir", str(compose_dir), "--json", "status"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 2


def test_local_build_notify_requires_explicit_opt_in_and_reports_local_build(
    tmp_path: Path,
) -> None:
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )

    # 1. Default (opt-in OFF): mi-health-link:prod-local MUST fail closed with PinnedVersionError.
    compose_dir_off, _, _ = _setup_workspace(
        tmp_path / "opt_in_off",
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=mi-health-link:prod-local",
            "MI_HEALTH_UPDATE_MODE=notify",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    rt_off = FakeRuntime(pin_ref="mi-health-link:prod-local", pin_oci_version="0.7.0")
    cfg_off = updater_mod.load_updater_config(compose_dir_off)
    assert cfg_off.allow_local_build_notify is False
    upd_off = updater_mod.ComposeUpdater(
        cfg_off, run_cmd=rt_off.run_cmd, http_get=_make_http_stub(rel, manifest_bytes)
    )
    rc_off, st_off = upd_off.run(action="run", scheduled=True)
    assert rc_off == 1
    assert st_off["outcome"] == "error"
    assert st_off["error_type"] == "PinnedVersionError"
    assert rt_off.up_count == 0

    # 2. Opt-in ON in notify mode: reads version from shared running mcp/sync image OCI label,
    #    does NOT masquerade as official repo, explicitly outputs local_build=True.
    compose_dir_on, _, env_file_on = _setup_workspace(
        tmp_path / "opt_in_on",
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=mi-health-link:prod-local",
            "MI_HEALTH_UPDATE_MODE=notify",
            "MI_HEALTH_UPDATE_ALLOW_LOCAL_BUILD_NOTIFY=true",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    orig_env = env_file_on.read_text(encoding="utf-8")
    rt_on = FakeRuntime(pin_ref="mi-health-link:prod-local", pin_oci_version="0.7.0")
    cfg_on = updater_mod.load_updater_config(compose_dir_on)
    assert cfg_on.allow_local_build_notify is True
    upd_on = updater_mod.ComposeUpdater(
        cfg_on, run_cmd=rt_on.run_cmd, http_get=_make_http_stub(rel, manifest_bytes)
    )
    rc_on, st_on = upd_on.run(action="run", scheduled=True)
    assert rc_on == 0, st_on
    assert st_on["outcome"] == "update_available"
    assert st_on["local_build"] is True
    assert st_on["current_version"] == "0.7.0"
    assert st_on["current_image"] == "mi-health-link:prod-local"
    assert st_on["current_image_repo"] == "mi-health-link"
    assert st_on["current_image_repo"] != updater_mod.OFFICIAL_IMAGE_REPO
    assert st_on["current_image_id"] == IMG_ID_OLD
    assert st_on["current_version_source"] == "running_container_oci_version"
    assert st_on["update_available"] is True
    assert st_on["auto_eligible"] is False
    assert "local_build" in st_on["ineligible_reasons"]
    assert "local_build=true" in upd_on.log_path.read_text(encoding="utf-8")
    human = updater_mod._format_human_status(st_on)
    assert "Local Build:     true" in human
    assert "repo=mi-health-link" in human
    assert env_file_on.read_text(encoding="utf-8") == orig_env
    assert rt_on.up_count == 0
    assert not rt_on.pulled_refs

    # 3. Opt-in ON + pre-launch releases/latest 404 -> explicit no_stable_release + local_build=True.
    def http_404(url: str, headers: Mapping[str, str], max_bytes: int) -> bytes:
        raise updater_mod.HttpStatusError(404, "Not Found", url=url)

    upd_404 = updater_mod.ComposeUpdater(cfg_on, run_cmd=rt_on.run_cmd, http_get=http_404)
    rc_404, st_404 = upd_404.run(action="run", scheduled=True)
    assert rc_404 == 0
    assert st_404["outcome"] == "no_stable_release"
    assert st_404["local_build"] is True
    assert st_404["current_version"] == "0.7.0"
    assert st_404["current_image_repo"] == "mi-health-link"
    assert "no_stable_release" in st_404["ineligible_reasons"]
    assert "local_build" in st_404["ineligible_reasons"]

    # 4. Opt-in ON + up-to-date v0.7.0 -> up_to_date with local_build=True.
    rel_same, manifest_same = _make_release_and_manifest(
        tag="v0.7.0", version="0.7.0", digest=DIGEST_OLD, auto_update=False, schema_version=1
    )
    upd_same = updater_mod.ComposeUpdater(
        cfg_on, run_cmd=rt_on.run_cmd, http_get=_make_http_stub(rel_same, manifest_same)
    )
    rc_same, st_same = upd_same.run(action="check")
    assert rc_same == 0
    assert st_same["outcome"] == "up_to_date"
    assert st_same["local_build"] is True
    assert st_same["auto_eligible"] is False


def test_local_build_opt_in_never_bypasses_auto_or_apply_official_pin(
    tmp_path: Path,
) -> None:
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    compose_dir, _, env_file = _setup_workspace(
        tmp_path,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=mi-health-link:prod-local",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_UPDATE_ALLOW_LOCAL_BUILD_NOTIFY=true",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    orig_env = env_file.read_text(encoding="utf-8")
    rt = FakeRuntime(pin_ref="mi-health-link:prod-local", pin_oci_version="0.7.0")
    cfg_auto = updater_mod.load_updater_config(compose_dir)
    upd_auto = updater_mod.ComposeUpdater(
        cfg_auto, run_cmd=rt.run_cmd, http_get=_make_http_stub(rel, manifest_bytes)
    )

    # auto mode MUST still fail closed with PinnedVersionError!
    rc_auto, st_auto = upd_auto.run(action="run", scheduled=True)
    assert rc_auto == 1
    assert st_auto["outcome"] == "error"
    assert st_auto["error_type"] == "PinnedVersionError"
    assert env_file.read_text(encoding="utf-8") == orig_env
    assert rt.up_count == 0
    assert not rt.pulled_refs

    # apply (and apply --allow-non-patch) MUST still fail closed with PinnedVersionError!
    cfg_notify = updater_mod.load_updater_config(
        compose_dir, mode_override="notify", allow_local_build_notify_override=True
    )
    upd_apply = updater_mod.ComposeUpdater(
        cfg_notify, run_cmd=rt.run_cmd, http_get=_make_http_stub(rel, manifest_bytes)
    )
    for allow_np in (False, True):
        rc_a, st_a = upd_apply.run(action="apply", allow_non_patch=allow_np)
        assert rc_a == 1
        assert st_a["outcome"] == "error"
        assert st_a["error_type"] == "PinnedVersionError"
    assert env_file.read_text(encoding="utf-8") == orig_env
    assert rt.up_count == 0

    # Defense-in-depth: even direct _execute_verified_apply rejects local_build!
    local_installed = updater_mod.InstalledImage(
        raw_ref="mi-health-link:prod-local",
        image="mi-health-link",
        version=updater_mod.SemVer(0, 7, 0),
        digest=None,
        local_build=True,
        image_id=IMG_ID_OLD,
        version_source="running_container_oci_version",
    )
    manifest = updater_mod.parse_and_validate_manifest(rel, manifest_bytes)
    mig = updater_mod.MigrationStatus(1, (), False, "test")
    dec = updater_mod.evaluate_update_eligibility(local_installed, manifest, mig)
    assert dec.auto_eligible is False
    assert dec.manual_apply_eligible is False
    with pytest.raises(updater_mod.PinnedVersionError):
        upd_apply._execute_verified_apply(local_installed, manifest, mig, dec)


@pytest.mark.parametrize(
    "label,env_image,rt_kwargs",
    [
        ("mismatched_mcp_sync_ids", "mi-health-link:prod-local", {"mcp_image_id": IMG_ID_OLD, "sync_image_id": IMG_ID_DRIFT}),
        ("sync_not_running", "mi-health-link:prod-local", {"sync_status": "exited"}),
        ("mcp_missing", "mi-health-link:prod-local", {"mcp_status": "missing"}),
        ("missing_oci_version", "mi-health-link:prod-local", {"pin_oci_version": None}),
        ("empty_oci_version", "mi-health-link:prod-local", {"pin_oci_version": ""}),
        ("prerelease_oci_version", "mi-health-link:prod-local", {"pin_oci_version": "0.7.0-rc.1"}),
        ("v_prefixed_oci_version", "mi-health-link:prod-local", {"pin_oci_version": "v0.7.0"}),
        ("leading_zero_oci_version", "mi-health-link:prod-local", {"pin_oci_version": "01.7.0"}),
        ("non_semver_oci_version", "mi-health-link:prod-local", {"pin_oci_version": "prod-local"}),
        ("two_part_oci_version", "mi-health-link:prod-local", {"pin_oci_version": "0.7"}),
        ("config_image_drifted_from_env", "mi-health-link:prod-local", {"mcp_config_image": "mi-health-link:other", "sync_config_image": "mi-health-link:other", "pin_image_present": False}),
        ("official_repo_latest_forbidden", "ghcr.io/alotofganlan/mi-health-link:latest", {"pin_ref": "ghcr.io/alotofganlan/mi-health-link:latest"}),
        ("official_repo_main_forbidden", "ghcr.io/alotofganlan/mi-health-link:main", {"pin_ref": "ghcr.io/alotofganlan/mi-health-link:main"}),
    ],
)
def test_local_build_notify_failure_branches_fail_closed(
    tmp_path: Path,
    label: str,
    env_image: str,
    rt_kwargs: dict[str, Any],
) -> None:
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    compose_dir, _, _ = _setup_workspace(
        tmp_path / label,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            f"MI_HEALTH_IMAGE={env_image}",
            "MI_HEALTH_UPDATE_MODE=notify",
            "MI_HEALTH_UPDATE_ALLOW_LOCAL_BUILD_NOTIFY=true",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    defaults: dict[str, Any] = {"pin_ref": env_image, "pin_oci_version": "0.7.0"}
    defaults.update(rt_kwargs)
    rt = FakeRuntime(**defaults)
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg, run_cmd=rt.run_cmd, http_get=_make_http_stub(rel, manifest_bytes)
    )
    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1, label
    assert status["outcome"] == "error", label
    assert status["error_type"] == "PinnedVersionError", label


def test_invalid_local_build_opt_in_bool_fails_closed(tmp_path: Path) -> None:
    compose_dir, _, _ = _setup_workspace(
        tmp_path,
        env_lines=[
            "MI_HEALTH_UPDATE_MODE=notify",
            "MI_HEALTH_UPDATE_ALLOW_LOCAL_BUILD_NOTIFY=maybe",
        ],
    )
    with pytest.raises(updater_mod.UpdaterError):
        updater_mod.load_updater_config(compose_dir)


def test_rollback_stops_writers_first_uses_atomic_acl_preserving_pg_restore_and_restores_named_volume(
    tmp_path: Path,
) -> None:
    compose_dir, _, env_file = _setup_workspace(
        tmp_path,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
            "MI_HEALTH_UPDATE_HEALTH_TIMEOUT_SECONDS=6",
        ],
    )
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    initial_vol = {
        "xiaomi-credentials.json": b'{"user_id":"orig","pass_token":"secret-tok"}\n',
        "state/sync-state.json": b'{"cursor":"orig-42"}\n',
    }
    rt = FakeRuntime(post_sync_health="unhealthy", volume_files=initial_vol)
    # Simulate corruption in named volume after deploy before rollback restores it.
    orig_run_cmd = rt.run_cmd

    def corrupting_run_cmd(cmd: Sequence[str], **kwargs):
        res = orig_run_cmd(cmd, **kwargs)
        argv = list(cmd)
        if len(argv) >= 2 and argv[0] == "docker" and argv[1] == "compose" and "up" in argv and "--force-recreate" not in argv:
            rt.volume_files["state/sync-state.json"] = b"CORRUPTED"
            rt.volume_files["stray-file.tmp"] = b"junk"
        return res

    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=corrupting_run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
        http_health_check=lambda port, timeout: (True, "ok"),
        sleep_fn=lambda _: None,
    )

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1
    assert status["outcome"] == "rolled_back"
    assert rt.stop_count == 1
    assert rt.volume_files == initial_vol

    # Verify ordering: compose stop mcp sync < pg_restore < volume restore < compose up --force-recreate
    cmd_list = [argv for argv, _ in rt.commands]
    idx_stop = next(
        i for i, argv in enumerate(cmd_list)
        if argv[:2] == ["docker", "compose"] and "stop" in argv and "mcp" in argv and "sync" in argv
    )
    idx_restore_db = next(
        i for i, argv in enumerate(cmd_list)
        if argv[:2] == ["docker", "compose"] and "exec" in argv and any("pg_restore" in a and "--list" not in a for a in argv)
    )
    idx_restore_vol = next(
        i for i, argv in enumerate(cmd_list)
        if argv[:2] == ["docker", "run"] and any("type=volume," in a and "readonly" not in a for a in argv)
    )
    idx_recreate = next(
        i for i, argv in enumerate(cmd_list)
        if argv[:2] == ["docker", "compose"] and "up" in argv and "--force-recreate" in argv
    )
    assert idx_stop < idx_restore_db < idx_restore_vol < idx_recreate

    # Verify pg_restore uses atomic transaction + exit-on-error AND preserves original ACLs/owners!
    restore_cmd_str = " ".join(cmd_list[idx_restore_db])
    assert "--clean" in restore_cmd_str
    assert "--if-exists" in restore_cmd_str
    assert "--single-transaction" in restore_cmd_str
    assert "--exit-on-error" in restore_cmd_str
    assert "--no-privileges" not in restore_cmd_str
    assert "--no-owner" not in restore_cmd_str

    # Verify backup-manifest records Compose named volume and no /data files leaked into compose_dir!
    backup_dir = Path(status["last_backup_dir"])
    bmanifest = json.loads((backup_dir / "backup-manifest.json").read_text(encoding="utf-8"))
    assert bmanifest["data_target_kind"] == "docker_volume"
    assert bmanifest["data_volume_name"] == "mi-health-link_mi_health_data"
    assert not (compose_dir / "xiaomi-credentials.json").exists()
    assert not (compose_dir / "data").exists()


def test_rollback_aborts_before_pg_restore_if_stopping_writers_fails(tmp_path: Path) -> None:
    compose_dir, _, _ = _setup_workspace(
        tmp_path,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime(post_sync_health="unhealthy", stop_rc=1)
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=rt.run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
        http_health_check=lambda port, timeout: (True, "ok"),
        sleep_fn=lambda _: None,
    )

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1
    assert status["outcome"] == "rollback_failed"
    assert status["manual_intervention_required"] is True
    # Must NEVER execute destructive pg_restore when writers could not be stopped!
    pg_restore_execs = [
        argv for argv, _ in rt.commands
        if argv[:2] == ["docker", "compose"] and "exec" in argv
        and any("pg_restore" in a and "--list" not in a for a in argv)
    ]
    assert pg_restore_execs == []


@pytest.mark.parametrize(
    "label,extra_env,rt_kwargs,expected_fragment",
    [
        (
            "external_unknown_policy_blocks",
            [
                "DATABASE_URL=postgresql://ext_app:AppPass123!@host.docker.internal:5432/mi_health_link",
                "MI_HEALTH_BACKUP_DATABASE_URL=postgresql://ext_bak:BakPass123!@127.0.0.1:5432/mi_health_link",
                "MI_HEALTH_DB_MODE=external",
            ],
            {"db_mode": "external"},
            "external postgresql recovery policy is unknown",
        ),
        (
            "external_shared_db_blocks_no_overwrite",
            [
                "DATABASE_URL=postgresql://ext_app:AppPass123!@host.docker.internal:5432/mi_health_link",
                "MI_HEALTH_BACKUP_DATABASE_URL=postgresql://ext_bak:BakPass123!@127.0.0.1:5432/mi_health_link",
                "MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=shared",
                "MI_HEALTH_DB_MODE=external",
            ],
            {"db_mode": "external"},
            "shared",
        ),
        (
            "external_dedicated_missing_restore_dsn_blocks",
            [
                "DATABASE_URL=postgresql://ext_app:AppPass123!@host.docker.internal:5432/mi_health_link",
                "MI_HEALTH_BACKUP_DATABASE_URL=postgresql://ext_bak:BakPass123!@127.0.0.1:5432/mi_health_link",
                "MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=dedicated",
                "MI_HEALTH_DB_MODE=external",
            ],
            {"db_mode": "external"},
            "mi_health_restore_database_url",
        ),
        (
            "external_dedicated_mismatched_db_name_blocks",
            [
                "DATABASE_URL=postgresql://ext_app:AppPass123!@host.docker.internal:5432/mi_health_link",
                "MI_HEALTH_BACKUP_DATABASE_URL=postgresql://ext_bak:BakPass123!@127.0.0.1:5432/mi_health_link",
                "MI_HEALTH_RESTORE_DATABASE_URL=postgresql://ext_owner:OwnPass123!@127.0.0.1:5432/other_app_db",
                "MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=dedicated",
                "MI_HEALTH_DB_MODE=external",
            ],
            {"db_mode": "external"},
            "does not match",
        ),
        (
            "missing_data_mount_on_containers_blocks",
            [],
            {"data_volume_name": None, "mcp_mounts": [], "sync_mounts": []},
            "missing /data recovery precondition",
        ),
        (
            "mismatched_mcp_sync_data_volumes_block",
            [],
            {
                "mcp_mounts": [{"Type": "volume", "Name": "vol_a", "Destination": "/data", "RW": True}],
                "sync_mounts": [{"Type": "volume", "Name": "vol_b", "Destination": "/data", "RW": True}],
            },
            "different /data targets",
        ),
    ],
)
def test_missing_or_unsafe_recovery_preconditions_block_upgrade_fail_closed(
    tmp_path: Path,
    label: str,
    extra_env: list[str],
    rt_kwargs: dict[str, Any],
    expected_fragment: str,
) -> None:
    compose_dir, _, env_file = _setup_workspace(
        tmp_path / label,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
            *extra_env,
        ],
    )
    orig_env = env_file.read_text(encoding="utf-8")
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime(**rt_kwargs)
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=rt.run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
        which=lambda name: f"/usr/bin/{name}",
    )

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1, label
    assert status["outcome"] == "error", label
    assert expected_fragment in status["message"].lower(), (label, status["message"])
    assert env_file.read_text(encoding="utf-8") == orig_env, label
    assert rt.up_count == 0, label
    assert not rt.pulled_refs, label


def test_host_data_dir_inside_project_compose_dir_is_rejected(tmp_path: Path) -> None:
    compose_dir, _, env_file = _setup_workspace(tmp_path)
    inside_data = compose_dir / "data"
    inside_data.mkdir()
    env_file.write_text(
        "\n".join(
            [
                "STORAGE_BACKEND=postgres",
                "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
                "MI_HEALTH_UPDATE_MODE=auto",
                "MI_HEALTH_SCHEMA_VERSION=1",
                f"MI_HEALTH_DATA_DIR={inside_data}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime(data_volume_name=None, mcp_mounts=[], sync_mounts=[])
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg, run_cmd=rt.run_cmd, http_get=_make_http_stub(rel, manifest_bytes)
    )

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1
    assert status["outcome"] == "error"
    assert "overlaps or resides inside" in status["message"].lower()
    assert rt.up_count == 0
    assert not rt.pulled_refs


def test_external_dedicated_rollback_uses_restore_dsn_atomically_preserving_acls(
    tmp_path: Path,
) -> None:
    compose_dir, _, env_file = _setup_workspace(
        tmp_path,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "DATABASE_URL=postgresql://ext_app:ExtSecretPass99!@host.docker.internal:5432/mi_health_link?sslmode=require",
            "MI_HEALTH_BACKUP_DATABASE_URL=postgresql://ext_backup:BackupSecretPass88!@127.0.0.1:5432/mi_health_link?sslmode=require",
            "MI_HEALTH_RESTORE_DATABASE_URL=postgresql://ext_owner:RestoreSecretPass77!@127.0.0.1:5432/mi_health_link?sslmode=require",
            "MI_HEALTH_EXTERNAL_DB_RESTORE_MODE=dedicated",
            "MI_HEALTH_DB_MODE=external",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime(db_mode="external", post_sync_health="unhealthy")
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=rt.run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
        http_health_check=lambda port, timeout: (True, "ok"),
        which=lambda name: f"/usr/bin/{name}",
        sleep_fn=lambda _: None,
    )

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1
    assert status["outcome"] == "rolled_back"
    assert rt.stop_count == 1

    # Host pg_restore must use dedicated MI_HEALTH_RESTORE_DATABASE_URL via PG* env,
    # with --single-transaction --exit-on-error and NO --no-privileges / --no-owner!
    restore_calls = [
        (argv, env)
        for argv, env in rt.commands
        if os.path.basename(argv[0]) == "pg_restore" and "--list" not in argv
    ]
    assert len(restore_calls) == 1
    r_argv, r_env = restore_calls[0]
    assert "--clean" in r_argv
    assert "--if-exists" in r_argv
    assert "--single-transaction" in r_argv
    assert "--exit-on-error" in r_argv
    assert "--no-privileges" not in r_argv
    assert "--no-owner" not in r_argv
    assert "RestoreSecretPass77!" not in " ".join(r_argv)
    assert r_env is not None
    assert r_env["PGUSER"] == "ext_owner"
    assert r_env["PGPASSWORD"] == "RestoreSecretPass77!"
    assert r_env["PGDATABASE"] == "mi_health_link"

    # Secrets must never leak into logs or status.
    combined = upd.status_path.read_text(encoding="utf-8") + upd.log_path.read_text(encoding="utf-8")
    assert "RestoreSecretPass77!" not in combined
    assert "BackupSecretPass88!" not in combined
    assert "ExtSecretPass99!" not in combined


def test_bind_mount_discovered_from_container_mounts_rolls_back_and_restores_in_place(
    tmp_path: Path,
) -> None:
    """Fix 1: bind mount /data without MI_HEALTH_DATA_DIR must record data_host_dir for rollback & in-place restore."""
    compose_dir, _, _ = _setup_workspace(
        tmp_path,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
            "MI_HEALTH_UPDATE_HEALTH_TIMEOUT_SECONDS=6",
        ],
    )
    host_data_dir = tmp_path / "external_data"
    (host_data_dir / "state").mkdir(parents=True)
    orig_creds = b'{"user_id":"bind-user","pass_token":"bind-secret"}\n'
    orig_state = b'{"cursor":"bind-42"}\n'
    (host_data_dir / "xiaomi-credentials.json").write_bytes(orig_creds)
    (host_data_dir / "state" / "sync-state.json").write_bytes(orig_state)

    bind_mounts = [
        {
            "Type": "bind",
            "Source": str(host_data_dir),
            "Destination": "/data",
            "RW": True,
        }
    ]
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime(
        data_volume_name=None,
        mcp_mounts=bind_mounts,
        sync_mounts=bind_mounts,
        post_sync_health="unhealthy",
    )
    orig_run_cmd = rt.run_cmd

    def corrupting_run(cmd: Sequence[str], **kwargs):
        res = orig_run_cmd(cmd, **kwargs)
        argv = list(cmd)
        if argv[:2] == ["docker", "compose"] and "up" in argv and "--force-recreate" not in argv:
            (host_data_dir / "state" / "sync-state.json").write_bytes(b"CORRUPTED_BIND")
            (host_data_dir / "stray.tmp").write_bytes(b"stray")
        return res

    cfg = updater_mod.load_updater_config(compose_dir)
    assert cfg.data_dir is None
    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=corrupting_run,
        http_get=_make_http_stub(rel, manifest_bytes),
        http_health_check=lambda port, timeout: (True, "ok"),
        sleep_fn=lambda _: None,
    )

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1
    assert status["outcome"] == "rolled_back", status
    assert status["rollback_succeeded"] is True
    assert status["manual_intervention_required"] is False
    assert (host_data_dir / "xiaomi-credentials.json").read_bytes() == orig_creds
    assert (host_data_dir / "state" / "sync-state.json").read_bytes() == orig_state
    assert not (host_data_dir / "stray.tmp").exists()

    backup_dir = Path(status["last_backup_dir"])
    bmanifest = json.loads((backup_dir / "backup-manifest.json").read_text(encoding="utf-8"))
    assert bmanifest["data_host_dir"] == str(host_data_dir.resolve())

    # Corrupt again and test in-place restore_backup() with target_data_dir=None.
    (host_data_dir / "state" / "sync-state.json").write_bytes(b"CORRUPTED_AGAIN")
    restored = upd.restore_backup(backup_dir)
    assert restored["data_restored"] is True
    assert restored["target_data_dir"] == str(host_data_dir.resolve())
    assert (host_data_dir / "state" / "sync-state.json").read_bytes() == orig_state


@pytest.mark.parametrize(
    "case_label,bad_manifest_bytes,expected_kw",
    [
        ("corrupt_json", b"{not-json!!!", "json"),
        (
            "untrusted_image",
            json.dumps(
                {
                    "version": "0.7.1",
                    "image": "registry.invalid/alotofganlan/mi-health-link",
                    "digest": DIGEST_NEW,
                    "auto_update": True,
                    "schema_version": 1,
                }
            ).encode("utf-8"),
            "registry.invalid",
        ),
        (
            "missing_digest",
            json.dumps(
                {
                    "version": "0.7.1",
                    "image": updater_mod.OFFICIAL_IMAGE_REPO,
                    "auto_update": True,
                    "schema_version": 1,
                }
            ).encode("utf-8"),
            "digest",
        ),
        (
            "missing_schema_version",
            json.dumps(
                {
                    "version": "0.7.1",
                    "image": updater_mod.OFFICIAL_IMAGE_REPO,
                    "digest": DIGEST_NEW,
                    "auto_update": True,
                }
            ).encode("utf-8"),
            "schema_version",
        ),
    ],
)
def test_releases_list_with_broken_newer_stable_and_valid_current_surfaces_error(
    tmp_path: Path,
    case_label: str,
    bad_manifest_bytes: bytes,
    expected_kw: str,
) -> None:
    """Fix 2: /releases=[broken v0.7.1, valid v0.7.0] on installed 0.7.0 must surface v0.7.1 error, NOT up_to_date."""
    compose_dir, _, _ = _setup_workspace(
        tmp_path / case_label,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    rel_071, _ = _make_release_and_manifest(tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW)
    rel_070, raw_070 = _make_release_and_manifest(tag="v0.7.0", version="0.7.0", digest=DIGEST_OLD)

    def http_get(url: str, headers: Mapping[str, str], max_bytes: int) -> bytes:
        if url == updater_mod.OFFICIAL_RELEASES_URL:
            return json.dumps([rel_071, rel_070]).encode("utf-8")
        if "v0.7.1" in url:
            return bad_manifest_bytes
        if "v0.7.0" in url:
            return raw_070
        raise AssertionError(f"Unexpected URL: {url}")

    rt = FakeRuntime()
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(cfg, run_cmd=rt.run_cmd, http_get=http_get)

    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1, (case_label, status)
    assert status["outcome"] == "error", (case_label, status)
    assert expected_kw in status["message"].lower(), (case_label, status["message"])
    assert rt.up_count == 0


def test_supabase_custom_backup_verifies_records_db_dump_and_restores(
    tmp_path: Path,
) -> None:
    """Fix 3: db_mode=supabase with custom backup/verify/restore must verify, record db.dump, and restore."""
    compose_dir, _, _ = _setup_workspace(
        tmp_path,
        env_lines=[
            "STORAGE_BACKEND=supabase",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
            "MI_HEALTH_DB_BACKUP_CMD=custom-sb-backup",
            "MI_HEALTH_DB_VERIFY_CMD=custom-sb-verify",
            "MI_HEALTH_DB_RESTORE_CMD=custom-sb-restore",
        ],
    )
    rt = FakeRuntime(db_mode="supabase")
    events: list[str] = []
    verify_rc = {"val": 0}
    orig_run = rt.run_cmd

    def custom_run(cmd: Sequence[str], *, env: Mapping[str, str] | None = None, **kwargs):
        argv = list(cmd)
        if argv[0] == "custom-sb-backup":
            events.append("sb_backup")
            assert env is not None and "MI_HEALTH_BACKUP_OUTPUT" in env
            Path(env["MI_HEALTH_BACKUP_OUTPUT"]).write_bytes(b"SUPABASE_SYNTH_DUMP_V1")
            return updater_mod.CommandResult(0, "", "")
        if argv[0] == "custom-sb-verify":
            events.append("sb_verify")
            return updater_mod.CommandResult(
                verify_rc["val"], "", "" if verify_rc["val"] == 0 else "verify failed"
            )
        if argv[0] == "custom-sb-restore":
            events.append("sb_restore")
            assert env is not None and "MI_HEALTH_BACKUP_INPUT" in env
            assert Path(env["MI_HEALTH_BACKUP_INPUT"]).read_bytes() == b"SUPABASE_SYNTH_DUMP_V1"
            return updater_mod.CommandResult(0, "", "")
        return orig_run(cmd, env=env, **kwargs)

    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(cfg, run_cmd=custom_run)

    # 1. Verify failure must abort backup cleanly.
    verify_rc["val"] = 1
    rc_fail, st_fail = upd.run(action="backup")
    assert rc_fail == 1
    assert st_fail["outcome"] == "error"
    assert events == ["sb_backup", "sb_verify"]

    # 2. Succeeding backup records db.dump in backup-manifest.json and restore_backup invokes restore cmd.
    events.clear()
    verify_rc["val"] = 0
    rc_ok, st_ok = upd.run(action="backup")
    assert rc_ok == 0, st_ok
    backup_dir = Path(st_ok["last_backup_dir"])
    bmanifest = json.loads((backup_dir / "backup-manifest.json").read_text(encoding="utf-8"))
    assert "db.dump" in bmanifest["files"]
    assert bmanifest["files"]["db.dump"]["size"] == len(b"SUPABASE_SYNTH_DUMP_V1")

    restored = upd.restore_backup(backup_dir)
    assert restored["db_restored"] is True
    assert events == ["sb_backup", "sb_verify", "sb_restore"]


def test_backup_enospc_during_manifest_write_is_wrapped_as_backup_error_and_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fix 4: OSError/ENOSPC during config or manifest write in create_and_verify_backup must not crash run()."""
    import errno

    compose_dir, _, _ = _setup_workspace(
        tmp_path,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime()
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg, run_cmd=rt.run_cmd, http_get=_make_http_stub(rel, manifest_bytes)
    )

    orig_atomic_write_json = updater_mod.atomic_write_json

    def fail_on_backup_manifest(path: Path, payload: Mapping[str, Any], mode: int = 0o600) -> None:
        if path.name == "backup-manifest.json":
            raise OSError(errno.ENOSPC, "No space left on device")
        orig_atomic_write_json(path, payload, mode=mode)

    monkeypatch.setattr(updater_mod, "atomic_write_json", fail_on_backup_manifest)
    rc, status = upd.run(action="run", scheduled=True)
    assert rc == 1
    assert status["outcome"] == "error"
    assert status["error_type"] == "BackupError"
    assert "enospc" in status["message"].lower()
    assert upd.status_path.is_file()
    assert upd.log_path.is_file()
    assert rt.up_count == 0
    # Partial backup directory must be cleaned up.
    assert not upd.backups_root.is_dir() or list(upd.backups_root.iterdir()) == []


def test_manual_apply_success_clears_manual_intervention_latch(tmp_path: Path) -> None:
    """Fix 5: Successful explicit apply must clear manual_intervention_required latch in state.json."""
    compose_dir, _, _ = _setup_workspace(
        tmp_path,
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=auto",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    rel, manifest_bytes = _make_release_and_manifest(
        tag="v0.7.1", version="0.7.1", digest=DIGEST_NEW, auto_update=True, schema_version=1
    )
    rt = FakeRuntime()
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg,
        run_cmd=rt.run_cmd,
        http_get=_make_http_stub(rel, manifest_bytes),
        http_health_check=lambda port, timeout: (True, "ok"),
        sleep_fn=lambda _: None,
    )
    upd.save_state(
        {
            "manual_intervention_required": True,
            "manual_intervention_reason": "previous db restore failed",
            "blocked_target_version": "0.7.1",
            "blocked_target_digest": DIGEST_NEW,
        }
    )

    # Auto mode is blocked while latch is set.
    rc_auto_blocked, st_blocked = upd.run(action="run", scheduled=True)
    assert rc_auto_blocked == 1
    assert st_blocked["outcome"] == "manual_intervention_required"

    # Explicit manual apply succeeds and clears the latch.
    rc_apply, st_apply = upd.run(action="apply")
    assert rc_apply == 0, st_apply
    assert st_apply["outcome"] == "updated"

    saved_state = upd.load_state()
    assert "manual_intervention_required" not in saved_state
    assert "blocked_target_version" not in saved_state
    assert "blocked_target_digest" not in saved_state
    assert saved_state["installed_version"] == "0.7.1"

    # Subsequent auto run is no longer locked out.
    cfg2 = updater_mod.load_updater_config(compose_dir)
    upd2 = updater_mod.ComposeUpdater(
        cfg2, run_cmd=rt.run_cmd, http_get=_make_http_stub(rel, manifest_bytes)
    )
    rc_after, st_after = upd2.run(action="run", scheduled=True)
    assert rc_after == 0
    assert st_after["outcome"] == "up_to_date"


def test_apply_blocked_reports_manual_reasons_and_pg_shorthand_drop_column_is_blocked(
    tmp_path: Path,
) -> None:
    """Fix 6: apply_blocked excludes auto-only reasons, and PG shorthand ALTER TABLE ... DROP col is blocked."""
    # 6a. Manual apply blocked on non_patch_release with auto_update=False must NOT report auto_update_disabled_in_manifest.
    compose_dir, _, _ = _setup_workspace(
        tmp_path / "manual_reasons",
        env_lines=[
            "STORAGE_BACKEND=postgres",
            "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            "MI_HEALTH_UPDATE_MODE=manual",
            "MI_HEALTH_SCHEMA_VERSION=1",
        ],
    )
    rel_minor, raw_minor = _make_release_and_manifest(
        tag="v0.8.0", version="0.8.0", digest=DIGEST_NEW, auto_update=False, schema_version=1
    )
    rt = FakeRuntime()
    cfg = updater_mod.load_updater_config(compose_dir)
    upd = updater_mod.ComposeUpdater(
        cfg, run_cmd=rt.run_cmd, http_get=_make_http_stub(rel_minor, raw_minor)
    )
    rc, status = upd.run(action="apply", allow_non_patch=False)
    assert rc == 1
    assert status["outcome"] == "apply_blocked"
    assert status["ineligible_reasons"] == ["non_patch_release"]
    assert "auto_update_disabled_in_manifest" not in status["message"]

    # 6b. PG shorthand DROP <col> is detected; non-column DROP CONSTRAINT / DROP DEFAULT are not false-positived.
    for destructive_sql in (
        "ALTER TABLE public.health_records DROP steps;",
        'ALTER TABLE public.health_records DROP IF EXISTS "steps" CASCADE;',
        "ALTER TABLE public.health_records ADD COLUMN extra INT, DROP steps;",
    ):
        reasons = updater_mod._detect_destructive_migration_operations(
            {"migration_plan": {"operations": [{"sql": destructive_sql}]}}
        )
        assert reasons, f"Expected destructive SQL to be caught: {destructive_sql}"

    for safe_sql in (
        "ALTER TABLE public.health_records DROP CONSTRAINT IF EXISTS fk_legacy;",
        "ALTER TABLE public.health_records ALTER COLUMN steps DROP DEFAULT;",
        "ALTER TABLE public.health_records ALTER COLUMN steps DROP NOT NULL;",
        "ALTER TABLE public.health_records ADD COLUMN note TEXT;",
    ):
        reasons = updater_mod._detect_destructive_migration_operations(
            {"migration_plan": {"operations": [{"sql": safe_sql}]}}
        )
        assert reasons == (), f"Unexpected false positive for safe SQL: {safe_sql} -> {reasons}"



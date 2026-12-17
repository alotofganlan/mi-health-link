from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import threading
import time

import pytest

from mi_health_link.config import load_settings
from mi_health_link.mcp_config import load_mcp_settings
from mi_health_link.storage import resolve_storage_backend
from mi_health_link.wake_weather import WakeWeather


ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = ROOT / "docker-compose.yml"
ENV_EXAMPLE = ROOT / ".env.example"
ENTRYPOINT = ROOT / "deploy" / "docker-entrypoint.sh"
UPDATE_SERVICE = ROOT / "deploy" / "mi-health-link-update.service"
UPDATE_TIMER = ROOT / "deploy" / "mi-health-link-update.timer"


def _render_compose(env_file: Path) -> dict:
    if not shutil.which("docker"):
        pytest.skip("docker CLI not available")
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(COMPOSE_FILE),
            "config",
            "--format",
            "json",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"docker compose config failed: {proc.stderr}"
    return json.loads(proc.stdout)


def test_compose_pins_0_7_0_supports_build_and_isolates_admin_secrets(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "STORAGE_BACKEND=postgres",
                "POSTGRES_ADMIN_PASSWORD=SyntheticPgAdminPassword123!",
                "POSTGRES_APP_PASSWORD=SyntheticPgAppPassword456!",
                "KEYCLOAK_DB_PASSWORD=SyntheticKcDbPassword789!",
                "KEYCLOAK_ADMIN=kc_super_admin",
                "KEYCLOAK_ADMIN_PASSWORD=SyntheticKcAdminPassword012!",
                "MIGRATION_DATABASE_URL=postgresql://mig_owner:MigSecret@postgres:5432/mi_health_link",
                "MI_HEALTH_BACKUP_DATABASE_URL=postgresql://backup_ro:BackupSecret@db.internal:5432/mi_health_link",
                "MI_HEALTH_UPDATE_MODE=auto",
                "MI_HEALTH_UPDATE_ALLOW_LOCAL_BUILD_NOTIFY=true",
                "MI_HEALTH_UPDATE_GITHUB_TOKEN=ghp_synthetic_updater_token_value",
                "MI_HEALTH_UPDATE_NTFY_TOKEN=ntfy_synthetic_updater_token",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = _render_compose(env_file)
    services = cfg["services"]

    # No docker socket mounted anywhere.
    assert "docker.sock" not in json.dumps(cfg)

    forbidden_keys = {
        "POSTGRES_ADMIN_PASSWORD",
        "POSTGRES_APP_PASSWORD",
        "KEYCLOAK_DB_PASSWORD",
        "KEYCLOAK_ADMIN",
        "KEYCLOAK_ADMIN_PASSWORD",
        "MIGRATION_DATABASE_URL",
        "MI_HEALTH_BACKUP_DATABASE_URL",
        "MI_HEALTH_UPDATE_MODE",
        "MI_HEALTH_UPDATE_ALLOW_LOCAL_BUILD_NOTIFY",
        "MI_HEALTH_UPDATE_GITHUB_TOKEN",
        "MI_HEALTH_UPDATE_NTFY_TOKEN",
    }
    forbidden_values = {
        "SyntheticPgAdminPassword123!",
        "SyntheticKcDbPassword789!",
        "SyntheticKcAdminPassword012!",
        "MigSecret",
        "BackupSecret",
        "ghp_synthetic_updater_token_value",
        "ntfy_synthetic_updater_token",
    }

    for svc_name in ("mcp", "sync"):
        svc = services[svc_name]
        assert svc["image"] == "ghcr.io/alotofganlan/mi-health-link:0.7.0"
        assert svc["build"]["dockerfile"] == "Dockerfile"
        assert svc["build"]["args"]["VERSION"] == "0.7.0"
        assert "env_file" not in svc
        env = svc["environment"]
        assert forbidden_keys.isdisjoint(env.keys()), (
            f"Admin/updater secrets leaked into {svc_name}: {forbidden_keys & set(env.keys())}"
        )
        serialized_env = json.dumps(env)
        for secret in forbidden_values:
            assert secret not in serialized_env, f"Secret value leaked into {svc_name}"
        assert env["DATABASE_URL"] == (
            "postgresql://mi_health_app:SyntheticPgAppPassword456!@postgres:5432/mi_health_link"
        )
        assert env["XIAOMI_CREDENTIALS_FILE"] == "/data/xiaomi-credentials.json"

    # Sync healthcheck must use structured sync-health, NOT legacy `test -f /tmp/sync-heartbeat`.
    sync_hc_test = services["sync"]["healthcheck"]["test"]
    assert sync_hc_test == ["CMD", "/usr/local/bin/docker-entrypoint.sh", "sync-health"]
    assert "sync-heartbeat" not in json.dumps(cfg)

    # MCP healthcheck checks /health JSON status == "ok".
    mcp_hc_test = " ".join(services["mcp"]["healthcheck"]["test"])
    assert "/health" in mcp_hc_test
    assert "status" in mcp_hc_test


def test_env_example_copy_works_with_compose_bundled_pg_and_keycloak_oidc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copying .env.example and setting Postgres + Keycloak OIDC must not break storage or OIDC."""
    env_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0" in env_text
    assert "MI_HEALTH_UPDATE_MODE=notify" in env_text

    env_file = tmp_path / ".env"
    env_file.write_text(
        env_text
        + "\n"
        + "\n".join(
            [
                "POSTGRES_ADMIN_PASSWORD=SyntheticAdminPass!",
                "POSTGRES_APP_PASSWORD=SyntheticAppPass!",
                "MCP_PUBLIC_URL=https://health.example.test/mcp",
                "MCP_OAUTH_ISSUER_URL=https://auth.example.test/realms/mi-health-link",
                "MCP_OAUTH_JWKS_URL=https://auth.example.test/realms/mi-health-link/protocol/openid-connect/certs",
                "MCP_ALLOWED_SUBJECT=11111111-2222-3333-4444-555555555555",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = _render_compose(env_file)
    mcp_env = cfg["services"]["mcp"]["environment"]
    sync_env = cfg["services"]["sync"]["environment"]

    # Feed exact rendered MCP container environment into real app config loaders.
    monkeypatch.chdir(tmp_path)
    clean_env = {k: str(v) for k, v in mcp_env.items() if v is not None}
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in clean_env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    settings = load_settings()
    assert resolve_storage_backend(settings) == "postgres"
    assert settings.database_url == (
        "postgresql://mi_health_app:SyntheticAppPass!@postgres:5432/mi_health_link"
    )
    assert settings.supabase_url is None
    assert settings.supabase_service_role_key is None

    mcp_settings = load_mcp_settings()
    assert mcp_settings.oauth_issuer_url == "https://auth.example.test/realms/mi-health-link"
    assert (
        mcp_settings.oauth_jwks_url
        == "https://auth.example.test/realms/mi-health-link/protocol/openid-connect/certs"
    )
    # Must default to MCP_PUBLIC_URL, NOT be hijacked by SUPABASE_AUTH_AUDIENCE=authenticated!
    assert mcp_settings.oauth_audience == "https://health.example.test/mcp"
    assert mcp_settings.has_supabase_consent is False
    assert mcp_settings.allowed_subject == "11111111-2222-3333-4444-555555555555"
    assert mcp_settings.required_scopes == ("openid",)

    # Empty-string defaults for optional weather URLs must fall back cleanly.
    weather = WakeWeather()
    assert weather.geocoder_url.startswith("https://")
    assert weather.weather_url.startswith("https://")

    # Sync env also resolves cleanly to postgres with empty-string optional settings.
    for key in list(os.environ):
        monkeypatch.delenv(key, raising=False)
    for key, value in sync_env.items():
        if value is not None:
            monkeypatch.setenv(key, str(value))
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    sync_settings = load_settings()
    assert resolve_storage_backend(sync_settings) == "postgres"


def test_compose_supports_external_byo_postgres_without_bundled_admin_password(
    tmp_path: Path,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "STORAGE_BACKEND=postgres",
                "DATABASE_URL=postgresql://ext_app:ExtSecret@host.docker.internal:5432/mi_health_link",
                "MI_HEALTH_IMAGE=ghcr.io/alotofganlan/mi-health-link:0.7.0",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cfg = _render_compose(env_file)
    for svc_name in ("mcp", "sync"):
        svc = cfg["services"][svc_name]
        assert (
            svc["environment"]["DATABASE_URL"]
            == "postgresql://ext_app:ExtSecret@host.docker.internal:5432/mi_health_link"
        )
        assert "host.docker.internal" in json.dumps(svc.get("extra_hosts", {}))


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def test_entrypoint_sync_health_detects_preflight_failure(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _write_exec(fake_bin / "mi-health-link", "#!/bin/sh\nexit 17\n")
    _write_exec(fake_bin / "mi-health-link-auto-sync", "#!/bin/sh\nexit 0\n")

    health_file = tmp_path / "sync-health.json"
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["SYNC_HEALTH_FILE"] = str(health_file)
    env["XIAOMI_CREDENTIALS_FILE"] = str(tmp_path / "creds.json")

    proc = subprocess.run(
        [str(ENTRYPOINT), "sync-loop"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 17
    data = json.loads(health_file.read_text(encoding="utf-8"))
    assert data["status"] == "failed"
    assert data["reason"] == "preflight_failed"
    assert data["last_exit_code"] == 17

    hc = subprocess.run(
        [str(ENTRYPOINT), "sync-health"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert hc.returncode == 1


def test_entrypoint_sync_loop_detects_sync_failure_and_success_and_shutdown(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    _write_exec(fake_bin / "mi-health-link", "#!/bin/sh\necho '{\"status\":\"ok\"}'\nexit 0\n")
    mode_file = tmp_path / "sync_rc"
    _write_exec(
        fake_bin / "mi-health-link-auto-sync",
        f"#!/bin/sh\nrc=$(cat '{mode_file}')\nexit \"$rc\"\n",
    )
    creds = tmp_path / "xiaomi-credentials.json"
    creds.write_text('{"user_id":"1"}\n', encoding="utf-8")
    health_file = tmp_path / "sync-health.json"

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["SYNC_HEALTH_FILE"] = str(health_file)
    env["XIAOMI_CREDENTIALS_FILE"] = str(creds)
    env["SYNC_INTERVAL_SECONDS"] = "60"
    env["SYNC_HEALTH_MAX_CONSECUTIVE_FAILURES"] = "1"

    # Case 1: first sync fails -> sync-health MUST report unhealthy (exit 1)!
    mode_file.write_text("2\n", encoding="utf-8")
    proc = subprocess.Popen(
        [str(ENTRYPOINT), "sync-loop"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if health_file.is_file():
                payload = json.loads(health_file.read_text(encoding="utf-8"))
                if payload.get("last_run_finished_at") is not None:
                    break
            time.sleep(0.1)
        payload = json.loads(health_file.read_text(encoding="utf-8"))
        assert payload["status"] == "failed"
        assert payload["reason"] == "sync_failed"
        assert payload["last_exit_code"] == 2
        assert payload["consecutive_failures"] == 1

        hc_fail = subprocess.run(
            [str(ENTRYPOINT), "sync-health"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert hc_fail.returncode == 1
        assert "status=failed" in hc_fail.stderr
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)

    # Case 2: sync succeeds -> sync-health returns 0; after SIGTERM -> returns 1.
    health_file.unlink(missing_ok=True)
    mode_file.write_text("0\n", encoding="utf-8")
    proc2 = subprocess.Popen(
        [str(ENTRYPOINT), "sync-loop"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if health_file.is_file():
                payload = json.loads(health_file.read_text(encoding="utf-8"))
                if payload.get("status") == "ok":
                    break
            time.sleep(0.1)
        payload = json.loads(health_file.read_text(encoding="utf-8"))
        assert payload["status"] == "ok"
        assert payload["last_exit_code"] == 0
        assert payload["consecutive_failures"] == 0
        assert payload["last_success_at"] is not None

        hc_ok = subprocess.run(
            [str(ENTRYPOINT), "sync-health"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert hc_ok.returncode == 0, hc_ok.stderr
    finally:
        proc2.send_signal(signal.SIGTERM)
        rc2 = proc2.wait(timeout=10)
        assert rc2 == 0

    hc_after_stop = subprocess.run(
        [str(ENTRYPOINT), "sync-health"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert hc_after_stop.returncode == 1


def test_entrypoint_sync_health_rejects_stale_stalled_dead_and_waiting_credentials(
    tmp_path: Path,
) -> None:
    health_file = tmp_path / "sync-health.json"
    env = os.environ.copy()
    env["SYNC_HEALTH_FILE"] = str(health_file)
    now = time.time()

    def check(payload: dict, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        health_file.write_text(json.dumps(payload), encoding="utf-8")
        run_env = env.copy()
        if extra_env:
            run_env.update(extra_env)
        return subprocess.run(
            [str(ENTRYPOINT), "sync-health"],
            env=run_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    base = {
        "pid": os.getpid(),
        "status": "ok",
        "reason": "sync_succeeded",
        "in_progress": False,
        "started_at": now - 10,
        "updated_at": now,
        "last_run_started_at": now - 5,
        "last_run_finished_at": now - 1,
        "last_success_at": now - 1,
        "last_error_at": None,
        "last_exit_code": 0,
        "consecutive_failures": 0,
        "interval_seconds": 900,
        "run_timeout_seconds": 900,
        "max_consecutive_failures": 1,
    }
    assert check(base).returncode == 0

    # Stale heartbeat.
    assert check({**base, "updated_at": now - 5000}).returncode == 1
    # Stalled active run.
    assert check({**base, "in_progress": True, "last_run_started_at": now - 2000}).returncode == 1
    # Dead PID.
    assert check({**base, "pid": 99999999}).returncode == 1
    # Still starting (not yet completed first sync).
    assert check({**base, "status": "starting", "last_exit_code": None, "last_success_at": None}).returncode == 1
    # Waiting credentials: fail-closed by default, allowed only with explicit opt-in.
    waiting = {**base, "status": "waiting_credentials", "reason": "missing_credentials", "last_success_at": None}
    assert check(waiting).returncode == 1
    assert check(waiting, {"SYNC_HEALTH_ALLOW_WAITING_CREDENTIALS": "true"}).returncode == 0


def test_entrypoint_mcp_health_checks_http_200_and_json_ok() -> None:
    state = {"status_code": 200, "body": {"status": "ok"}}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            raw = json.dumps(state["body"]).encode("utf-8")
            self.send_response(state["status_code"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = os.environ.copy()
        env["MCP_PORT"] = str(port)

        ok_res = subprocess.run(
            [str(ENTRYPOINT), "mcp-health"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert ok_res.returncode == 0

        state["body"] = {"status": "degraded"}
        bad_body = subprocess.run(
            [str(ENTRYPOINT), "mcp-health"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert bad_body.returncode == 1

        state["status_code"] = 503
        state["body"] = {"status": "ok"}
        bad_code = subprocess.run(
            [str(ENTRYPOINT), "mcp-health"],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert bad_code.returncode == 1
    finally:
        server.shutdown()
        server.server_close()


def test_systemd_updater_unit_and_timer_files() -> None:
    service_text = UPDATE_SERVICE.read_text(encoding="utf-8")
    timer_text = UPDATE_TIMER.read_text(encoding="utf-8")

    assert "Type=oneshot" in service_text
    assert "mi-health-link-update.py" in service_text
    assert "run --scheduled" in service_text
    assert "UMask=0077" in service_text
    assert "EnvironmentFile=" not in service_text

    assert "OnCalendar=daily" in timer_text
    assert "Persistent=true" in timer_text
    assert "Unit=mi-health-link-update.service" in timer_text
    assert stat.S_IMODE(ENTRYPOINT.stat().st_mode) & 0o111

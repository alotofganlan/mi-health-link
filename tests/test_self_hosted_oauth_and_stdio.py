from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from urllib.parse import quote

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from mi_health_link.mcp_auth import JWTTokenVerifier
from mi_health_link.mcp_config import MCPSettings, load_mcp_settings
from mi_health_link.mcp_server import create_mcp_app
from mi_health_link.postgres_reader import PostgresHealthReader
from mi_health_link.postgres_schema import init_postgres_schema
from mi_health_link.postgres_store import PostgresStore


KEYCLOAK_ISSUER = "https://auth.example.com/realms/mi-health-link"
KEYCLOAK_JWKS_URL = f"{KEYCLOAK_ISSUER}/protocol/openid-connect/certs"
MCP_PUBLIC_URL = "https://health.example.com/mcp"
ALLOWED_SUBJECT = "kc-user-00000000-0000-4000-8000-000000000001"
KID_SIG = "kc-sig-rs256"
KID_EC = "kc-sig-es256"
KID_ENC = "kc-enc-rsa-oaep"


def _clear_all_auth_and_supabase_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "SUPABASE_URL",
        "SUPABASE_SERVICE_ROLE_KEY",
        "SUPABASE_AUTH_ISSUER_URL",
        "SUPABASE_AUTH_JWKS_URL",
        "SUPABASE_AUTH_AUDIENCE",
        "SUPABASE_PROJECT_URL",
        "SUPABASE_PUBLISHABLE_KEY",
        "MCP_PUBLIC_URL",
        "MCP_HOST",
        "MCP_PORT",
        "MCP_OAUTH_ISSUER_URL",
        "MCP_OAUTH_JWKS_URL",
        "MCP_OAUTH_AUDIENCE",
        "MCP_ALLOWED_SUBJECT",
        "MCP_REQUIRED_SCOPES",
        "MCP_TRANSPORT",
        "STORAGE_BACKEND",
        "DATABASE_URL",
        "POSTGRES_DSN",
    ):
        monkeypatch.delenv(key, raising=False)


def _find_pg_bin(name: str) -> str | None:
    direct = shutil.which(name)
    if direct:
        return direct
    for candidate in sorted(Path("/usr/lib/postgresql").glob(f"*/bin/{name}"), reverse=True):
        if candidate.is_file():
            return str(candidate)
    return None


@pytest.fixture(scope="module")
def oauth_postgres_dsn(tmp_path_factory: pytest.TempPathFactory):
    initdb = _find_pg_bin("initdb")
    pg_ctl = _find_pg_bin("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.skip("Local PostgreSQL binaries (initdb/pg_ctl) are not installed")

    base = tmp_path_factory.mktemp("pg_oauth_stdio")
    data_dir = base / "pgdata"
    sock_dir = base / "pgsock"
    log_file = base / "postgres.log"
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

    dsn = f"postgresql://postgres@/postgres?host={quote(str(sock_dir), safe='')}"
    init_postgres_schema(dsn)
    store = PostgresStore(dsn=dsn)
    t_sample = int(datetime(2026, 9, 16, 8, 0, 0, tzinfo=timezone.utc).timestamp())
    store.upsert_normalized_records([
        {
            "key": "steps",
            "sid": "watch-1",
            "time": t_sample,
            "value": {"steps": 4321},
            "metrics": {"steps": 4321},
        },
        {
            "key": "heart_rate",
            "sid": "watch-1",
            "time": t_sample,
            "value": {"bpm": 72},
        },
    ])
    try:
        yield dsn
    finally:
        subprocess.run(
            [pg_ctl, "-D", str(data_dir), "-m", "fast", "-w", "stop"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )


def _keycloak_jwks(rsa_sig_key, rsa_enc_key, ec_sig_key) -> dict[str, Any]:
    sig_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(rsa_sig_key.public_key()))
    sig_jwk.update({"kid": KID_SIG, "use": "sig", "alg": "RS256"})

    enc_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(rsa_enc_key.public_key()))
    enc_jwk.update({"kid": KID_ENC, "use": "enc", "alg": "RSA-OAEP"})

    ec_jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(ec_sig_key.public_key()))
    ec_jwk.update({"kid": KID_EC, "use": "sig", "alg": "ES256"})

    return {"keys": [enc_jwk, sig_jwk, ec_jwk]}


def _mint_jwt(
    key,
    *,
    algorithm: str = "RS256",
    kid: str = KID_SIG,
    sub: str = ALLOWED_SUBJECT,
    iss: str = KEYCLOAK_ISSUER,
    aud: str | list[str] = MCP_PUBLIC_URL,
    scope: str = "openid profile",
    azp: str = "mi-health-link-mcp-client",
    expires_delta: timedelta = timedelta(minutes=10),
) -> str:
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": sub,
        "iss": iss,
        "aud": aud,
        "iat": int(now.timestamp()),
        "exp": int((now + expires_delta).timestamp()),
        "scope": scope,
        "azp": azp,
    }
    headers = {"kid": kid} if kid else None
    return jwt.encode(payload, key, algorithm=algorithm, headers=headers)


def test_mcp_config_accepts_self_hosted_oauth_without_supabase_env_and_requires_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_all_auth_and_supabase_env(monkeypatch)
    monkeypatch.setenv("MCP_PUBLIC_URL", MCP_PUBLIC_URL)
    monkeypatch.setenv("MCP_OAUTH_ISSUER_URL", KEYCLOAK_ISSUER)
    monkeypatch.setenv("MCP_OAUTH_JWKS_URL", KEYCLOAK_JWKS_URL)
    monkeypatch.setenv("MCP_ALLOWED_SUBJECT", ALLOWED_SUBJECT)

    settings = load_mcp_settings()
    assert settings.oauth_issuer_url == KEYCLOAK_ISSUER
    assert settings.oauth_jwks_url == KEYCLOAK_JWKS_URL
    assert settings.oauth_audience == MCP_PUBLIC_URL
    assert settings.allowed_subject == ALLOWED_SUBJECT
    assert settings.has_supabase_consent is False
    assert not hasattr(settings, "auth_mode")
    assert not hasattr(settings, "oauth_enabled")

    # Explicit MCP_OAUTH_AUDIENCE overrides default
    monkeypatch.setenv("MCP_OAUTH_AUDIENCE", "mi-health-link-api")
    assert load_mcp_settings().oauth_audience == "mi-health-link-api"

    # Missing MCP_ALLOWED_SUBJECT must fail closed
    monkeypatch.delenv("MCP_ALLOWED_SUBJECT")
    with pytest.raises(ValueError, match="MCP_ALLOWED_SUBJECT"):
        load_mcp_settings()


def test_keycloak_style_jwks_and_jwt_verification() -> None:
    rsa_sig = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_enc = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ec_sig = ec.generate_private_key(ec.SECP256R1())
    jwks = _keycloak_jwks(rsa_sig, rsa_enc, ec_sig)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == KEYCLOAK_JWKS_URL:
            return httpx.Response(200, json=jwks)
        return httpx.Response(404)

    settings = MCPSettings(
        public_url=MCP_PUBLIC_URL,
        host="127.0.0.1",
        port=8765,
        supabase_issuer_url=KEYCLOAK_ISSUER,
        supabase_jwks_url=KEYCLOAK_JWKS_URL,
        allowed_subject=ALLOWED_SUBJECT,
        required_scopes=("openid",),
        supabase_audience=MCP_PUBLIC_URL,
    )
    verifier = JWTTokenVerifier(settings, transport=httpx.MockTransport(handler))

    # Accepts RS256 with list aud + Keycloak azp
    rs_token = _mint_jwt(rsa_sig, aud=[MCP_PUBLIC_URL, "account"])
    verified = asyncio.run(verifier.verify_token(rs_token))
    assert verified is not None
    assert verified.subject == ALLOWED_SUBJECT
    assert verified.client_id == "mi-health-link-mcp-client"

    # Accepts ES256
    ec_token = _mint_jwt(ec_sig, algorithm="ES256", kid=KID_EC)
    verified_ec = asyncio.run(verifier.verify_token(ec_token))
    assert verified_ec is not None
    assert verified_ec.subject == ALLOWED_SUBJECT

    # Rejects token signed with Keycloak encryption key (use="enc")
    enc_token = _mint_jwt(rsa_enc, kid=KID_ENC)
    assert asyncio.run(verifier.verify_token(enc_token)) is None


def test_remote_http_oauth_discovery_authorized_call_and_all_rejections_without_data_read(
    oauth_postgres_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_all_auth_and_supabase_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", oauth_postgres_dsn)
    monkeypatch.setenv("STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("MCP_PUBLIC_URL", MCP_PUBLIC_URL)
    monkeypatch.setenv("MCP_OAUTH_ISSUER_URL", KEYCLOAK_ISSUER)
    monkeypatch.setenv("MCP_OAUTH_JWKS_URL", KEYCLOAK_JWKS_URL)
    monkeypatch.setenv("MCP_OAUTH_AUDIENCE", MCP_PUBLIC_URL)
    monkeypatch.setenv("MCP_ALLOWED_SUBJECT", ALLOWED_SUBJECT)
    monkeypatch.setenv("MCP_REQUIRED_SCOPES", "openid")

    rsa_sig = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_enc = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_forged = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ec_sig = ec.generate_private_key(ec.SECP256R1())
    jwks = _keycloak_jwks(rsa_sig, rsa_enc, ec_sig)

    def jwks_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == KEYCLOAK_JWKS_URL:
            return httpx.Response(200, json=jwks)
        return httpx.Response(404)

    settings = load_mcp_settings()
    verifier = JWTTokenVerifier(settings, transport=httpx.MockTransport(jwks_handler))

    real_reader = PostgresHealthReader(dsn=oauth_postgres_dsn)

    class SpyReader:
        def __init__(self) -> None:
            self.query_calls = 0

        def query(self, *args, **kwargs):
            self.query_calls += 1
            return real_reader.query(*args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(real_reader, name)

    spy = SpyReader()
    app = create_mcp_app(settings, token_verifier=verifier, health_reader=spy)

    mcp_tool_call_body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "get_health_data",
            "arguments": {
                "metric": "steps",
                "start_at": "2026-09-16T00:00:00Z",
                "end_at": "2026-09-16T23:59:59Z",
            },
        },
    }
    mcp_headers = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    async def run() -> None:
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://health.example.com",
            ) as client:
                # 1. Protected resource discovery points to self-hosted Keycloak issuer
                discovery = await client.get("/.well-known/oauth-protected-resource/mcp")
                assert discovery.status_code == 200
                meta = discovery.json()
                assert meta["resource"] == MCP_PUBLIC_URL
                assert meta["authorization_servers"] == [KEYCLOAK_ISSUER]
                assert meta["scopes_supported"] == ["openid"]

                # 2. Supabase consent route returns 404 when external OAuth server is used
                consent = await client.get(
                    "/oauth/consent",
                    params={"authorization_id": "synthetic-id"},
                )
                assert consent.status_code == 404

                # 3. Every invalid auth case MUST be rejected and NEVER read data!
                rejected_cases: list[tuple[str, str | None]] = [
                    ("missing_header", None),
                    ("forged_signature", _mint_jwt(rsa_forged)),
                    ("expired_token", _mint_jwt(rsa_sig, expires_delta=timedelta(minutes=-5))),
                    ("wrong_issuer", _mint_jwt(rsa_sig, iss="https://evil.example/realms/other")),
                    ("wrong_audience", _mint_jwt(rsa_sig, aud="https://other-api.example/mcp")),
                    ("wrong_subject", _mint_jwt(rsa_sig, sub="other-user-uuid")),
                    ("missing_scope", _mint_jwt(rsa_sig, scope="profile email")),
                    (
                        "legacy_hs256_token",
                        jwt.encode(
                            {
                                "sub": ALLOWED_SUBJECT,
                                "iss": KEYCLOAK_ISSUER,
                                "aud": MCP_PUBLIC_URL,
                                "exp": int((datetime.now(timezone.utc) + timedelta(minutes=10)).timestamp()),
                                "scope": "openid",
                            },
                            "legacy-shared-secret-key-not-asymmetric-32bytes",
                            algorithm="HS256",
                            headers={"kid": KID_SIG},
                        ),
                    ),
                    (
                        "legacy_opaque_jwt",
                        "eyJhbGciOiJIUzI1NiJ9.legacy.token",
                    ),
                ]

                for case_name, token in rejected_cases:
                    headers = dict(mcp_headers)
                    if token is not None:
                        headers["Authorization"] = f"Bearer {token}"
                    resp = await client.post("/mcp", json=mcp_tool_call_body, headers=headers)
                    assert resp.status_code in (401, 403), f"{case_name} returned {resp.status_code}"
                    assert spy.query_calls == 0, f"{case_name} leaked a database query!"

                # 4. Valid Keycloak RS256 token succeeds, exposes Mi Health Link display name,
                #    and reads real PostgreSQL data
                valid_token = _mint_jwt(rsa_sig, aud=[MCP_PUBLIC_URL, "account"])
                auth_headers = {**mcp_headers, "Authorization": f"Bearer {valid_token}"}
                init_resp = await client.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 0,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {},
                            "clientInfo": {"name": "pytest-http-client", "version": "1.0"},
                        },
                    },
                    headers=auth_headers,
                )
                assert init_resp.status_code == 200
                assert init_resp.json()["result"]["serverInfo"]["name"] == "Mi Health Link"

                ok_resp = await client.post("/mcp", json=mcp_tool_call_body, headers=auth_headers)
                assert ok_resp.status_code == 200
                payload = ok_resp.json()
                assert payload["result"]["isError"] is False
                structured = payload["result"]["structuredContent"]
                assert structured["count"] == 1
                assert structured["records"][0]["value"] == {"steps": 4321}
                assert spy.query_calls == 1

    asyncio.run(run())


def test_local_stdio_mcp_works_without_supabase_over_real_subprocess_and_postgres(
    oauth_postgres_dsn: str,
) -> None:
    # Build a clean environment with zero SUPABASE_* and zero MCP_OAUTH_* variables.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("SUPABASE_")
        and not k.startswith("MCP_")
    }
    env["PYTHON_DOTENV_DISABLED"] = "1"
    env["DATABASE_URL"] = oauth_postgres_dsn
    env["STORAGE_BACKEND"] = "postgres"

    proc = subprocess.Popen(
        [sys.executable, "-m", "mi_health_link.mcp_server", "--transport", "stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None

    def send(msg: dict[str, Any]) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def recv() -> dict[str, Any]:
        line = proc.stdout.readline()
        assert line, f"stdio server exited early; stderr={proc.stderr.read() if proc.stderr else ''}"
        return json.loads(line)

    try:
        send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest-stdio-client", "version": "1.0"},
            },
        })
        init_resp = recv()
        assert init_resp["id"] == 1
        assert init_resp["result"]["serverInfo"]["name"] == "Mi Health Link"

        send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools_resp = recv()
        tool_names = {tool["name"] for tool in tools_resp["result"]["tools"]}
        assert {"get_available_metrics", "get_health_data", "get_morning_context", "sync_now"}.issubset(
            tool_names
        )

        send({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "get_health_data",
                "arguments": {
                    "metric": "heart_rate",
                    "start_at": "2026-09-16T00:00:00Z",
                    "end_at": "2026-09-16T23:59:59Z",
                },
            },
        })
        hr_resp = recv()
        assert hr_resp["id"] == 3
        assert hr_resp["result"]["isError"] is False
        assert hr_resp["result"]["structuredContent"]["count"] == 1
        assert hr_resp["result"]["structuredContent"]["records"][0]["bpm"] == 72
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_mcp_main_loads_dotenv_before_selecting_transport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging
    import mi_health_link.mcp_server as mcp_server

    _clear_all_auth_and_supabase_env(monkeypatch)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("MCP_TRANSPORT=stdio\n", encoding="utf-8")

    ran: list[str] = []

    class FakeStdioServer:
        def run(self, *, transport: str) -> None:
            ran.append(transport)

    monkeypatch.setattr(
        mcp_server,
        "create_stdio_mcp_server",
        lambda settings: FakeStdioServer(),
    )

    root_logger = logging.getLogger()
    httpx_logger = logging.getLogger("httpx")
    httpcore_logger = logging.getLogger("httpcore")
    prev_root_level = root_logger.level
    prev_root_handlers = list(root_logger.handlers)
    prev_httpx_level = httpx_logger.level
    prev_httpcore_level = httpcore_logger.level
    try:
        mcp_server.main([])
    finally:
        os.environ.pop("MCP_TRANSPORT", None)
        root_logger.setLevel(prev_root_level)
        root_logger.handlers[:] = prev_root_handlers
        httpx_logger.setLevel(prev_httpx_level)
        httpcore_logger.setLevel(prev_httpcore_level)
    assert ran == ["stdio"]


def test_keycloak_realm_template_uses_mi_health_link_display_names_and_placeholders() -> None:
    realm_path = (
        Path(__file__).resolve().parents[1]
        / "deploy"
        / "self-hosted"
        / "keycloak"
        / "mi-health-link-realm.json"
    )
    realm = json.loads(realm_path.read_text(encoding="utf-8"))
    assert realm["realm"] == "mi-health-link"
    assert realm["displayName"] == "Mi Health Link"
    assert realm["clients"][0]["clientId"] == "mi-health-link-mcp-client"
    assert realm["clients"][0]["name"] == "Mi Health Link MCP Client"
    aud_mapper = realm["clientScopes"][0]["protocolMappers"][0]
    assert aud_mapper["config"]["included.custom.audience"] == "https://health.example.com/mcp"

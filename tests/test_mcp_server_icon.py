from __future__ import annotations

import base64
import hashlib
from pathlib import Path
import struct
import time

from mcp.server.auth.provider import AccessToken
from starlette.testclient import TestClient

from mi_health_link.mcp_config import LocalMCPSettings, MCPSettings
from mi_health_link.mcp_server import (
    _load_server_icon_bytes,
    _server_icon_version,
    create_mcp_app,
    create_stdio_mcp_server,
)


class _StubTokenVerifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        if token == "valid-test-token":
            return AccessToken(
                token=token,
                client_id="test-client",
                scopes=["openid"],
                expires_at=int(time.time()) + 300,
            )
        return None


def _http_settings(public_url: str = "https://health.example.com/mcp") -> MCPSettings:
    return MCPSettings(
        public_url=public_url,
        host="127.0.0.1",
        port=8765,
        supabase_issuer_url="https://auth.example.com/realms/mi-health-link",
        supabase_jwks_url="https://auth.example.com/realms/mi-health-link/protocol/openid-connect/certs",
        allowed_subject="00000000-0000-0000-0000-000000000001",
        required_scopes=("openid",),
        supabase_audience=public_url,
    )


def test_bundled_icon_is_clean_180x180_png_and_packaged() -> None:
    raw = _load_server_icon_bytes()
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    pos = 8
    chunk_types: list[str] = []
    width = height = 0
    while pos < len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8].decode("ascii")
        cdata = raw[pos + 8 : pos + 8 + length]
        chunk_types.append(ctype)
        if ctype == "IHDR":
            width, height = struct.unpack(">II", cdata[:8])
        pos += 12 + length
    assert (width, height) == (180, 180)
    assert not ({"tEXt", "iTXt", "zTXt", "eXIf"} & set(chunk_types))

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    assert '"static/*.png"' in pyproject.read_text(encoding="utf-8")


def test_stdio_server_exposes_icon_data_uri() -> None:
    expected_sha = hashlib.sha256(_load_server_icon_bytes()).hexdigest()
    srv = create_stdio_mcp_server(LocalMCPSettings())
    assert srv.name == "Mi Health Link"
    icons = srv.icons or []
    assert len(icons) == 1
    icon = icons[0]
    assert icon.mime_type == "image/png"
    assert icon.sizes == ["180x180"]
    assert icon.src.startswith("data:image/png;base64,")
    decoded = base64.b64decode(icon.src.split(",", 1)[1])
    assert hashlib.sha256(decoded).hexdigest() == expected_sha


def test_http_server_exposes_versioned_same_origin_icon_routes_and_keeps_mcp_auth() -> None:
    expected_bytes = _load_server_icon_bytes()
    expected_ver = _server_icon_version()
    assert len(expected_ver) == 8
    assert expected_ver == hashlib.sha256(expected_bytes).hexdigest()[:8]

    settings = _http_settings("https://health.example.com/custom/mcp")
    app = create_mcp_app(settings, token_verifier=_StubTokenVerifier())

    with TestClient(app, base_url="https://health.example.com") as client:
        for path in (
            f"/icon.png?v={expected_ver}",
            f"/favicon.ico?v={expected_ver}",
            "/icon.png",
            "/favicon.ico",
        ):
            r_get = client.get(path)
            assert r_get.status_code == 200
            assert r_get.headers["content-type"].startswith("image/png")
            assert r_get.headers.get("x-content-type-options") == "nosniff"
            assert r_get.content == expected_bytes

            r_head = client.head(path)
            assert r_head.status_code == 200
            assert r_head.headers["content-type"].startswith("image/png")

        init_body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        }
        r_unauth = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json=init_body,
        )
        assert r_unauth.status_code == 401

        r_init = client.post(
            "/mcp",
            headers={
                "Authorization": "Bearer valid-test-token",
                "Accept": "application/json, text/event-stream",
            },
            json=init_body,
        )
        assert r_init.status_code == 200
        payload = r_init.json()
        server_info = payload["result"]["serverInfo"]
        assert server_info["name"] == "Mi Health Link"
        assert server_info["icons"] == [
            {
                "src": f"https://health.example.com/icon.png?v={expected_ver}",
                "mimeType": "image/png",
                "sizes": ["180x180"],
            }
        ]

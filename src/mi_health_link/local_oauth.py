from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import hashlib
import json
import os
import re
import secrets
import time
from urllib.parse import urlencode

import jwt
from jwt.utils import base64url_decode, base64url_encode
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import ASGIApp

from .mcp_config import _required_env, _parse_scopes, _parse_port, load_mcp_settings
from .mcp_server import create_mcp_app, _transport_security
from .sqlite_migration import SQLiteHealthReader


class LocalOAuthConfigError(ValueError):
    """Raised when local SQLite or self-hosted OAuth configuration is invalid."""


@dataclass(frozen=True)
class RegisteredOAuthClient:
    client_id: str
    redirect_uris: tuple[str, ...]
    client_secret: str | None = None
    scopes: tuple[str, ...] = ("openid",)


@dataclass(frozen=True)
class LocalMCPAppSettings:
    public_url: str
    host: str
    port: int
    sqlite_path: Path
    oauth_issuer_url: str
    signing_key_pem: str
    allowed_subject: str
    required_scopes: tuple[str, ...]
    registered_clients: tuple[RegisteredOAuthClient, ...]
    signing_key_id: str = "local-key-1"
    access_token_ttl_seconds: int = 3600
    auth_code_ttl_seconds: int = 300


def load_local_oauth_mcp_settings() -> LocalMCPAppSettings:
    try:
        clients = []
        for item in json.loads(_required_env("MCP_LOCAL_OAUTH_CLIENTS_JSON")):
            redirects = item["redirect_uris"]
            scopes = item.get("scopes", ["openid"])
            if (not item["client_id"] or not isinstance(redirects, list) or not redirects
                    or not isinstance(scopes, list) or not all(isinstance(x, str) for x in redirects + scopes)
                    or any(c.client_id == item["client_id"] for c in clients)):
                raise ValueError
            clients.append(RegisteredOAuthClient(
                item["client_id"], tuple(redirects), item.get("client_secret"), tuple(scopes)
            ))
        if not clients:
            raise ValueError
        return LocalMCPAppSettings(
            public_url=_required_env("MCP_PUBLIC_URL").rstrip("/"),
            host=os.getenv("MCP_HOST", "127.0.0.1"),
            port=_parse_port(os.getenv("MCP_PORT", "8765")),
            sqlite_path=Path(_required_env("MCP_SQLITE_PATH")),
            oauth_issuer_url=_required_env("MCP_LOCAL_OAUTH_ISSUER_URL").rstrip("/"),
            signing_key_pem=_required_env("MCP_LOCAL_OAUTH_SIGNING_KEY"),
            allowed_subject=_required_env("MCP_ALLOWED_SUBJECT"),
            required_scopes=_parse_scopes(os.getenv("MCP_REQUIRED_SCOPES", "openid")),
            registered_clients=tuple(clients),
        )
    except (ValueError, KeyError, TypeError):
        raise LocalOAuthConfigError("Invalid local OAuth configuration or signing key") from None


class _Verifier:
    def __init__(self, settings, public_key):
        self.settings = settings
        self.key = public_key

    async def verify_token(self, token: str) -> AccessToken | None:
        settings = self.settings
        try:
            signature = token.rsplit(".", 1)[-1].encode()
            if base64url_encode(base64url_decode(signature)) != signature:
                return None
            claims = jwt.decode(
                token, self.key, algorithms=["RS256"], issuer=settings.oauth_issuer_url,
                audience=settings.public_url, options={"require": ["exp", "sub", "scope"]},
            )
            if claims["sub"] != settings.allowed_subject or not isinstance(claims["scope"], str):
                return None
            scopes = claims["scope"].split()
            if not set(settings.required_scopes).issubset(scopes):
                return None
            return AccessToken(token=token, client_id=claims.get("client_id", claims["sub"]),
                               scopes=scopes, expires_at=claims["exp"])
        except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
            return None


@dataclass(frozen=True)
class _Grant:
    client: RegisteredOAuthClient
    redirect: str
    challenge: str
    scope: str
    expires: float


def _error(name: str):
    return JSONResponse({"error": name}, status_code=400)


def create_local_mcp_app(
    settings: LocalMCPAppSettings,
    *,
    clock: Callable[[], float] | None = None,
    identity_resolver: Callable[[Any], str | None] | None = None,
    health_reader: Any | None = None,
) -> ASGIApp:
    """Read-only MCP app. The host must supply a trusted identity resolver."""
    try:
        key = load_pem_private_key(settings.signing_key_pem.encode(), password=None)
        if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
            raise ValueError
    except (ValueError, TypeError):
        raise LocalOAuthConfigError("Invalid OAuth RSA signing key") from None
    now = clock or time.time
    grants: dict[str, _Grant] = {}
    clients = {c.client_id: c for c in settings.registered_clients}
    reader = health_reader or SQLiteHealthReader(settings.sqlite_path)
    server = MCPServer(
        "Xiaomi Health",
        token_verifier=_Verifier(settings, key.public_key()),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(settings.oauth_issuer_url),
            resource_server_url=AnyHttpUrl(settings.public_url),
            required_scopes=list(settings.required_scopes),
        ),
    )

    @server.tool()
    def get_health_data(metric: str, start_at: str, end_at: str,
                        limit: int = 500, offset: int = 0) -> dict[str, Any]:
        return reader.query(metric, start_at=start_at, end_at=end_at, limit=limit, offset=offset)

    @server.custom_route("/health", methods=["GET"])
    async def health(request: Request):
        return JSONResponse({"status": "ok"})

    @server.custom_route("/authorize", methods=["GET"])
    async def authorize(request: Request):
        q = request.query_params
        client = clients.get(q.get("client_id"))
        redirect = q.get("redirect_uri")
        scope = q.get("scope", "")
        challenge = q.get("code_challenge", "")
        if (not client or redirect not in client.redirect_uris
                or q.get("response_type") != "code" or q.get("resource") != settings.public_url
                or q.get("code_challenge_method") != "S256"
                or not re.fullmatch("[A-Za-z0-9_-]{43}", challenge)
                or not set(settings.required_scopes) <= set(scope.split()) <= set(client.scopes)):
            return _error("invalid_request")
        if identity_resolver is None or identity_resolver(request) != settings.allowed_subject:
            return JSONResponse({"error": "access_denied"}, status_code=403)
        for old in list(grants):
            if grants[old].expires <= now():
                del grants[old]
        code = secrets.token_urlsafe(32)
        grants[code] = _Grant(client, redirect, challenge, scope, now() + settings.auth_code_ttl_seconds)
        query = urlencode({"code": code, "state": q.get("state", "")})
        return RedirectResponse(redirect + ("&" if "?" in redirect else "?") + query, 302)

    @server.custom_route("/token", methods=["POST"])
    async def token(request: Request):
        form = await request.form()
        grant = grants.pop(form.get("code"), None)
        verifier = form.get("code_verifier", "")
        if (not grant or now() >= grant.expires or form.get("grant_type") != "authorization_code"
                or form.get("redirect_uri") != grant.redirect
                or form.get("client_id") != grant.client.client_id
                or form.get("resource") != settings.public_url
                or not isinstance(verifier, str)
                or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)):
            return _error("invalid_grant")
        secret = grant.client.client_secret
        if secret is not None and not secrets.compare_digest(secret.encode(), str(form.get("client_secret", "")).encode()):
            return _error("invalid_client")
        digest = base64url_encode(hashlib.sha256(verifier.encode()).digest()).decode()
        if not secrets.compare_digest(digest, grant.challenge):
            return _error("invalid_grant")
        issued = int(now())
        ttl = settings.access_token_ttl_seconds
        access = jwt.encode({
            "iss": settings.oauth_issuer_url, "aud": settings.public_url,
            "sub": settings.allowed_subject, "scope": grant.scope,
            "client_id": grant.client.client_id, "iat": issued, "exp": issued + ttl,
        }, key, algorithm="RS256", headers={"kid": settings.signing_key_id})
        return JSONResponse({"access_token": access, "token_type": "Bearer",
                             "expires_in": ttl, "scope": grant.scope},
                            headers={"Cache-Control": "no-store"})

    return server.streamable_http_app(
        host=settings.host, json_response=True, stateless_http=True,
        transport_security=_transport_security(settings),
    )


def create_app_from_env(
    *,
    clock: Callable[[], float] | None = None,
    identity_resolver: Callable[[Any], str | None] | None = None,
    health_reader: Any | None = None,
) -> ASGIApp:
    if "MCP_SQLITE_PATH" in os.environ or any(k.startswith("MCP_LOCAL_OAUTH_") for k in os.environ):
        return create_local_mcp_app(load_local_oauth_mcp_settings(), clock=clock,
                                    identity_resolver=identity_resolver, health_reader=health_reader)
    return create_mcp_app(load_mcp_settings())

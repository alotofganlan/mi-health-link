from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import hashlib
import json
import os
import re
import secrets
import time
from urllib.parse import urlencode, urlsplit

import jwt
from jwt.utils import base64url_decode, base64url_encode
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from pydantic import AnyHttpUrl
from starlette.routing import Route
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import ASGIApp

from .mcp_config import _required_env, _parse_scopes, _parse_port
from .mcp_server import _transport_security
from .postgres_reader import PostgresHealthReader


class SelfHostedOAuthConfigError(ValueError):
    """Raised when self-hosted OAuth configuration is invalid."""


@dataclass(frozen=True)
class RegisteredOAuthClient:
    client_id: str
    redirect_uris: tuple[str, ...]
    client_secret: str | None = field(default=None, repr=False)
    scopes: tuple[str, ...] = ("openid",)


@dataclass(frozen=True)
class SelfHostedOAuthSettings:
    public_url: str
    host: str
    port: int
    oauth_issuer_url: str
    signing_key_pem: str = field(repr=False)
    allowed_subject: str
    required_scopes: tuple[str, ...]
    registered_clients: tuple[RegisteredOAuthClient, ...]
    signing_key_id: str = "self-hosted-key-1"
    access_token_ttl_seconds: int = 3600
    auth_code_ttl_seconds: int = 300


def load_self_hosted_oauth_settings() -> SelfHostedOAuthSettings:
    try:
        key = os.getenv("MCP_SELF_HOSTED_OAUTH_SIGNING_KEY", "").strip()
        if not key:
            key = Path(_required_env("MCP_SELF_HOSTED_OAUTH_SIGNING_KEY_FILE")).read_text().strip()
        if not key:
            raise ValueError
        clients = []
        for item in json.loads(_required_env("MCP_SELF_HOSTED_OAUTH_CLIENTS_JSON")):
            redirects = item["redirect_uris"]
            scopes = item.get("scopes", ["openid"])
            secret = item.get("client_secret")
            if (not isinstance(item["client_id"], str) or not item["client_id"]
                    or (secret is not None and (not isinstance(secret, str) or not secret))
                    or not scopes or not isinstance(redirects, list) or not redirects
                    or not isinstance(scopes, list) or not all(isinstance(x, str) and x for x in redirects + scopes)
                    or any("#" in uri for uri in redirects)
                    or any(c.client_id == item["client_id"] for c in clients)):
                raise ValueError
            clients.append(RegisteredOAuthClient(
                item["client_id"], tuple(redirects), secret, tuple(scopes)
            ))
        if not clients:
            raise ValueError
        return SelfHostedOAuthSettings(
            public_url=_required_env("MCP_PUBLIC_URL").rstrip("/"),
            host=os.getenv("MCP_HOST", "127.0.0.1"),
            port=_parse_port(os.getenv("MCP_PORT", "8765")),
            oauth_issuer_url=_required_env("MCP_SELF_HOSTED_OAUTH_ISSUER_URL").rstrip("/"),
            signing_key_pem=key,
            allowed_subject=_required_env("MCP_ALLOWED_SUBJECT"),
            required_scopes=_parse_scopes(os.getenv("MCP_REQUIRED_SCOPES", "openid")),
            registered_clients=tuple(clients),
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise SelfHostedOAuthConfigError("Invalid local OAuth configuration or signing key") from None


class SelfHostedOAuthProvider:
    """Real in-process OAuth 2.1 Authorization Code + PKCE S256 provider and JWT verifier.

    Uses a single unified clock callable for both token issuance and token verification.
    Only external user identity confirmation is supplied via ``identity_resolver``.
    """

    def __init__(
        self,
        settings: SelfHostedOAuthSettings,
        *,
        clock: Callable[[], float] | None = None,
        identity_resolver: Callable[[Any], str | None] | None = None,
    ) -> None:
        self.settings = settings
        self.clock = clock or time.time
        self.identity_resolver = identity_resolver
        try:
            key = load_pem_private_key(settings.signing_key_pem.encode(), password=None)
            if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
                raise ValueError
        except (ValueError, TypeError):
            raise SelfHostedOAuthConfigError("Invalid OAuth RSA signing key") from None
        self._key = key
        self._public_key = key.public_key()
        self._clients = {c.client_id: c for c in settings.registered_clients}
        self._grants: dict[str, _Grant] = {}

    async def verify_token(self, token: str) -> AccessToken | None:
        settings = self.settings
        try:
            signature = token.rsplit(".", 1)[-1].encode()
            if base64url_encode(base64url_decode(signature)) != signature:
                return None
            if jwt.get_unverified_header(token).get("kid") != settings.signing_key_id:
                return None
            # PyJWT uses wall time. Check all NumericDates against the issuer clock below.
            claims = jwt.decode(
                token, self._public_key, algorithms=["RS256"],
                issuer=settings.oauth_issuer_url, audience=settings.public_url,
                options={
                    "require": ["exp", "sub", "scope", "iat"],
                    "verify_exp": False, "verify_iat": False, "verify_nbf": False,
                },
            )
            now = self.clock()
            if any(type(claims[k]) is not int for k in ("iat", "exp", "nbf") if k in claims):
                return None
            if not claims["iat"] <= now < claims["exp"] or claims.get("nbf", now) > now:
                return None
            if claims["sub"] != settings.allowed_subject or not isinstance(claims["scope"], str):
                return None
            scopes = claims["scope"].split()
            if not set(settings.required_scopes).issubset(scopes):
                return None
            return AccessToken(token=token, client_id=claims.get("client_id", claims["sub"]),
                               scopes=scopes, expires_at=claims["exp"], subject=claims["sub"])
        except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
            return None


    async def authorize(self, request: Request) -> JSONResponse | RedirectResponse:
        settings = self.settings
        grants = self._grants
        identity_resolver = self.identity_resolver
        q = request.query_params
        if len(q.multi_items()) != len(q):
            return _error("invalid_request")
        client = self._clients.get(q.get("client_id"))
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
        now = self.clock()
        for old in list(grants):
            if grants[old].expires <= now:
                del grants[old]
        code = secrets.token_urlsafe(32)
        grants[code] = _Grant(client, redirect, challenge, scope, now + settings.auth_code_ttl_seconds)
        query = urlencode({"code": code, "state": q.get("state", "")})
        return RedirectResponse(redirect + ("&" if "?" in redirect else "?") + query, 302)

    async def token(self, request: Request) -> JSONResponse:
        settings = self.settings
        grants = self._grants
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
            return _error("invalid_request")
        form = await request.form()
        if len(form.multi_items()) != len(form):
            return _error("invalid_request")
        grant = grants.pop(form.get("code"), None)
        verifier = form.get("code_verifier", "")
        if (not grant or self.clock() >= grant.expires or form.get("grant_type") != "authorization_code"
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
        issued = int(self.clock())
        ttl = settings.access_token_ttl_seconds
        access = jwt.encode({
            "iss": settings.oauth_issuer_url, "aud": settings.public_url,
            "sub": settings.allowed_subject, "scope": grant.scope,
            "client_id": grant.client.client_id, "iat": issued, "exp": issued + ttl,
        }, self._key, algorithm="RS256", headers={"kid": settings.signing_key_id})
        return JSONResponse({"access_token": access, "token_type": "Bearer",
                             "expires_in": ttl, "scope": grant.scope},
                            headers={"Cache-Control": "no-store"})


@dataclass(frozen=True)
class _Grant:
    client: RegisteredOAuthClient
    redirect: str
    challenge: str
    scope: str
    expires: float


def _error(name: str):
    return JSONResponse({"error": name}, status_code=400)


def create_self_hosted_oauth_mcp_app(
    settings: SelfHostedOAuthSettings,
    *,
    clock: Callable[[], float] | None = None,
    identity_resolver: Callable[[Any], str | None] | None = None,
    health_reader: Any | None = None,
) -> ASGIApp:
    """Expose only authorized reads. The host supplies trusted identity confirmation."""
    provider = SelfHostedOAuthProvider(settings, clock=clock, identity_resolver=identity_resolver)
    reader = health_reader if health_reader is not None else PostgresHealthReader(
        _required_env("DATABASE_URL")
    )
    server = MCPServer(
        "Mi Health Link",
        token_verifier=provider,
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

    server.custom_route("/authorize", methods=["GET"])(provider.authorize)
    server.custom_route("/token", methods=["POST"])(provider.token)

    app = server.streamable_http_app(
        host=settings.host, json_response=True, stateless_http=True,
        transport_security=_transport_security(settings),
    )

    # Preserve the exact JWT issuer. AnyHttpUrl adds a slash to origin-only URLs.
    async def metadata(request: Request):
        return JSONResponse({
            "resource": settings.public_url,
            "authorization_servers": [settings.oauth_issuer_url],
            "scopes_supported": list(settings.required_scopes),
            "bearer_methods_supported": ["header"],
        }, headers={"Access-Control-Allow-Origin": "*"})

    path = "/.well-known/oauth-protected-resource" + urlsplit(settings.public_url).path
    app.routes[:] = [Route(path, metadata)] + [r for r in app.routes if r.path != path]
    return app

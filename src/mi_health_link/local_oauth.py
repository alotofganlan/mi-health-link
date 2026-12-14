from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from starlette.types import ASGIApp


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
    raise NotImplementedError("Local OAuth MCP settings loader is not implemented yet")


def create_local_mcp_app(
    settings: LocalMCPAppSettings,
    *,
    clock: Callable[[], float] | None = None,
    identity_resolver: Callable[[Any], str | None] | None = None,
    health_reader: Any | None = None,
) -> ASGIApp:
    raise NotImplementedError("Local SQLite + self-hosted OAuth MCP app is not implemented yet")


def create_app_from_env(
    *,
    clock: Callable[[], float] | None = None,
    identity_resolver: Callable[[Any], str | None] | None = None,
    health_reader: Any | None = None,
) -> ASGIApp:
    raise NotImplementedError("Mode-aware MCP app loader is not implemented yet")

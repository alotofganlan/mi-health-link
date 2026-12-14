from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from starlette.types import ASGIApp


class SelfHostedOAuthConfigError(ValueError):
    """Raised when self-hosted OAuth 2.1 configuration is invalid or incomplete."""


@dataclass(frozen=True)
class RegisteredOAuthClient:
    client_id: str
    redirect_uris: tuple[str, ...]
    client_secret: str | None = None
    scopes: tuple[str, ...] = ("openid",)


@dataclass(frozen=True)
class SelfHostedOAuthSettings:
    public_url: str
    host: str
    port: int
    oauth_issuer_url: str
    signing_key_pem: str
    allowed_subject: str
    required_scopes: tuple[str, ...]
    registered_clients: tuple[RegisteredOAuthClient, ...]
    signing_key_id: str = "self-hosted-key-1"
    access_token_ttl_seconds: int = 3600
    auth_code_ttl_seconds: int = 300


def load_self_hosted_oauth_settings() -> SelfHostedOAuthSettings:
    raise NotImplementedError("Self-hosted OAuth settings loader is not implemented yet")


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
        self.clock = clock
        self.identity_resolver = identity_resolver

    async def verify_token(self, token: str) -> Any | None:
        raise NotImplementedError("SelfHostedOAuthProvider.verify_token is not implemented yet")


def create_self_hosted_oauth_mcp_app(
    settings: SelfHostedOAuthSettings,
    *,
    clock: Callable[[], float] | None = None,
    identity_resolver: Callable[[Any], str | None] | None = None,
    health_reader: Any | None = None,
) -> ASGIApp:
    raise NotImplementedError("Self-hosted OAuth MCP app is not implemented yet")

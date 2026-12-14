from __future__ import annotations

from dataclasses import dataclass
import os

from dotenv import load_dotenv

from .algo_curse import (
    DEFAULT_ALGO_CURSE_MAX_AGE_DAYS,
    resolve_algo_curse_file_env,
    resolve_algo_curse_max_age_days_env,
)


@dataclass(frozen=True)
class MCPSettings:
    public_url: str
    host: str
    port: int
    supabase_issuer_url: str
    supabase_jwks_url: str
    allowed_subject: str
    required_scopes: tuple[str, ...]
    supabase_project_url: str | None = None
    supabase_publishable_key: str | None = None
    supabase_audience: str = "authenticated"
    algo_curse_file: str | None = None
    algo_curse_max_age_days: int = DEFAULT_ALGO_CURSE_MAX_AGE_DAYS

    @property
    def oauth_issuer_url(self) -> str:
        return self.supabase_issuer_url

    @property
    def oauth_jwks_url(self) -> str:
        return self.supabase_jwks_url

    @property
    def oauth_audience(self) -> str:
        return self.supabase_audience

    @property
    def has_supabase_consent(self) -> bool:
        return bool(self.supabase_project_url and self.supabase_publishable_key)


@dataclass(frozen=True)
class LocalMCPSettings:
    algo_curse_file: str | None = None
    algo_curse_max_age_days: int = DEFAULT_ALGO_CURSE_MAX_AGE_DAYS


def _required_env(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def _required_any_env(*names: str) -> tuple[str, str]:
    for name in names:
        value = (os.getenv(name) or "").strip()
        if value:
            return name, value
    joined = " or ".join(names)
    raise ValueError(f"Missing required environment variable: {joined}")


def _parse_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise ValueError("MCP_PORT must be an integer") from exc
    if not 1 <= port <= 65535:
        raise ValueError("MCP_PORT must be between 1 and 65535")
    return port


def _parse_scopes(value: str) -> tuple[str, ...]:
    scopes = tuple(part.strip() for part in value.split(",") if part.strip())
    if not scopes:
        raise ValueError("MCP_REQUIRED_SCOPES must contain at least one scope")
    return scopes


def load_local_mcp_settings() -> LocalMCPSettings:
    load_dotenv()
    return LocalMCPSettings(
        algo_curse_file=resolve_algo_curse_file_env(),
        algo_curse_max_age_days=resolve_algo_curse_max_age_days_env(),
    )


def load_mcp_settings() -> MCPSettings:
    load_dotenv()
    public_url = _required_env("MCP_PUBLIC_URL").rstrip("/")
    issuer_env, issuer_raw = _required_any_env(
        "MCP_OAUTH_ISSUER_URL",
        "SUPABASE_AUTH_ISSUER_URL",
    )
    _, jwks_url = _required_any_env(
        "MCP_OAUTH_JWKS_URL",
        "SUPABASE_AUTH_JWKS_URL",
    )
    explicit_audience = (
        os.getenv("MCP_OAUTH_AUDIENCE")
        or os.getenv("SUPABASE_AUTH_AUDIENCE")
        or ""
    ).strip()
    default_audience = (
        public_url if issuer_env == "MCP_OAUTH_ISSUER_URL" else "authenticated"
    )
    audience = explicit_audience or default_audience

    supabase_project_url = (
        os.getenv("SUPABASE_PROJECT_URL") or ""
    ).strip().rstrip("/") or None
    supabase_publishable_key = (
        os.getenv("SUPABASE_PUBLISHABLE_KEY") or ""
    ).strip() or None
    if bool(supabase_project_url) != bool(supabase_publishable_key):
        raise ValueError(
            "SUPABASE_PROJECT_URL and SUPABASE_PUBLISHABLE_KEY must be configured together"
        )

    return MCPSettings(
        public_url=public_url,
        host=(os.getenv("MCP_HOST") or "127.0.0.1").strip() or "127.0.0.1",
        port=_parse_port((os.getenv("MCP_PORT") or "8765").strip()),
        supabase_issuer_url=issuer_raw.rstrip("/"),
        supabase_jwks_url=jwks_url,
        allowed_subject=_required_env("MCP_ALLOWED_SUBJECT"),
        required_scopes=_parse_scopes(os.getenv("MCP_REQUIRED_SCOPES") or "openid"),
        supabase_project_url=supabase_project_url,
        supabase_publishable_key=supabase_publishable_key,
        supabase_audience=audience,
        algo_curse_file=resolve_algo_curse_file_env(),
        algo_curse_max_age_days=resolve_algo_curse_max_age_days_env(),
    )

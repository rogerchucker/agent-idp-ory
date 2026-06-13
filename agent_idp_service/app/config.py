from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.getenv("AGENT_IDP_DATA_DIR", BASE_DIR / "data"))
STATE_FILE = DATA_DIR / "state.json"
AUDIT_FILE = DATA_DIR / "audit.log"
KEYS_FILE = DATA_DIR / "keys.json"


@dataclass(frozen=True)
class Settings:
    app_env: str = os.getenv("APP_ENV", "development")
    issuer: str = os.getenv("AGENT_IDP_ISSUER", "https://idp.local.agent")
    agent_token_audience: str = os.getenv("AGENT_TOKEN_AUDIENCE", "agent-idp-platform")
    capability_token_audience: str = os.getenv("CAPABILITY_TOKEN_AUDIENCE", "tool-gateway")
    agent_token_ttl_seconds: int = int(os.getenv("AGENT_TOKEN_TTL_SECONDS", "900"))
    capability_token_ttl_seconds: int = int(os.getenv("CAPABILITY_TOKEN_TTL_SECONDS", "300"))
    # Skill-access (CIBA) settings — Authorization Server for the Skill Gateway PEP.
    # Audience must match the gateway's GATEWAY_AUDIENCE (default "skill-gateway").
    skill_token_audience: str = os.getenv("SKILL_TOKEN_AUDIENCE", "skill-gateway")
    skill_token_ttl_seconds: int = int(os.getenv("SKILL_TOKEN_TTL_SECONDS", "600"))
    ciba_request_ttl_seconds: int = int(os.getenv("CIBA_REQUEST_TTL_SECONDS", "300"))
    ciba_poll_interval_seconds: int = int(os.getenv("CIBA_POLL_INTERVAL_SECONDS", "5"))
    # Default tier applied to a newly registered skill (deny-by-default → "guarded").
    skill_default_tier: str = os.getenv("SKILL_DEFAULT_TIER", "guarded")
    # Comma-separated allow-list of agent subjects (ServiceAccount identities) permitted
    # to request guarded/read-only skills. Empty == deny all (fail closed). "*" == allow any.
    skill_client_allowlist: str = os.getenv("SKILL_CLIENT_ALLOWLIST", "")
    opa_url: str = os.getenv("OPA_URL", "")
    database_url: str = os.getenv("DATABASE_URL", "")
    admin_api_key: str = os.getenv("ADMIN_API_KEY", "")
    internal_api_key: str = os.getenv("INTERNAL_API_KEY", "")
    signing_key_pem: str = os.getenv("AGENT_IDP_SIGNING_KEY_PEM", "")
    signing_key_kid: str = os.getenv("AGENT_IDP_SIGNING_KEY_KID", "cap-key-2026-01")
    log_level: str = os.getenv("LOG_LEVEL", "INFO")

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    def skill_allowlist(self) -> set[str]:
        return {item.strip() for item in self.skill_client_allowlist.split(",") if item.strip()}

    def client_allowed(self, subject: str) -> bool:
        allow = self.skill_allowlist()
        return "*" in allow or subject in allow

    def validate(self) -> None:
        if self.is_production:
            if not self.database_url:
                raise RuntimeError("DATABASE_URL is required in production")
            if not self.admin_api_key:
                raise RuntimeError("ADMIN_API_KEY is required in production")
            if not self.internal_api_key:
                raise RuntimeError("INTERNAL_API_KEY is required in production")
            if not self.signing_key_pem:
                raise RuntimeError("AGENT_IDP_SIGNING_KEY_PEM is required in production")


SETTINGS = Settings()

# Backward-compatible constants used by existing modules.
ISSUER = SETTINGS.issuer
AGENT_TOKEN_AUDIENCE = SETTINGS.agent_token_audience
CAPABILITY_TOKEN_AUDIENCE = SETTINGS.capability_token_audience
AGENT_TOKEN_TTL_SECONDS = SETTINGS.agent_token_ttl_seconds
CAPABILITY_TOKEN_TTL_SECONDS = SETTINGS.capability_token_ttl_seconds
OPA_URL = SETTINGS.opa_url

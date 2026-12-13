"""Central configuration, read from environment variables (``.env`` via python-dotenv).

Secrets (API keys, signing keys) are only ever read here, never logged or echoed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).resolve().parent.parent


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    db_path: Path
    seed_path: Path
    policies_dir: Path
    cedar_dir: Path
    chroma_dir: Path
    log_dir: Path
    auth_mode: str  # "demo" | "oidc_local" | "oidc"
    session_signing_key: str | None
    obo_signing_key: str | None
    oidc_issuer: str | None
    oidc_audience: str | None
    oidc_role_claim: str
    oidc_key_path: Path
    session_ttl_s: int
    rag_mode: str  # "chroma" | "keyword"
    guardrails_mode: str

    @property
    def demo_auth(self) -> bool:
        return self.auth_mode == "demo"

    @property
    def local_oidc(self) -> bool:
        return self.auth_mode == "oidc_local"

    @property
    def login_enabled(self) -> bool:
        """Synthetic-user sign-in (demo JWT or the local OIDC issuer) - never a real IdP."""
        return self.demo_auth or self.local_oidc


def get_settings() -> Settings:
    """Read settings on each call so tests can monkeypatch the environment."""
    return Settings(
        db_path=Path(os.getenv("RETAIL_DB_PATH", ROOT / "data" / "retail_orders.db")),
        seed_path=Path(os.getenv("RETAIL_SEED_PATH", ROOT / "data" / "seed_data.json")),
        policies_dir=Path(os.getenv("POLICY_DOCS_DIR", ROOT / "data" / "policies")),
        cedar_dir=Path(os.getenv("CEDAR_POLICY_DIR", ROOT / "policies")),
        chroma_dir=Path(os.getenv("CHROMA_DIR", ROOT / "data" / "chroma")),
        log_dir=Path(os.getenv("LOG_DIR", ROOT / "logs")),
        auth_mode=os.getenv("AUTH_MODE", "demo").strip().lower(),
        session_signing_key=os.getenv("SESSION_SIGNING_KEY"),
        obo_signing_key=os.getenv("OBO_SIGNING_KEY"),
        oidc_issuer=os.getenv("OIDC_ISSUER"),
        oidc_audience=os.getenv("OIDC_AUDIENCE"),
        oidc_role_claim=os.getenv("OIDC_ROLE_CLAIM", "role"),
        oidc_key_path=Path(os.getenv("OIDC_LOCAL_KEY_PATH", ROOT / "data" / "oidc" / "private_key.pem")),
        session_ttl_s=_int("SESSION_TTL_S", 3600),
        rag_mode=os.getenv("RAG_MODE", "chroma").strip().lower(),
        guardrails_mode=os.getenv("GUARDRAILS_MODE", "FULL"),
    )

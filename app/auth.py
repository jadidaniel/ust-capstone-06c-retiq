"""L1 control 1 - authentication. Two modes, selected by ``AUTH_MODE``:

* ``demo`` (default): ``POST /api/v1/auth/demo-login`` issues a short-lived HS256 JWT
  signed with ``SESSION_SIGNING_KEY`` for a synthetic user from the ``users`` table.
* ``oidc_local``: a file-based local OpenID Connect issuer (``app/oidc_local.py``) signs RS256
  tokens with a key kept in a PEM file and publishes discovery + JWKS documents.
* ``oidc``: bearer tokens from any OIDC issuer (Auth0, Entra ID, Cognito, Keycloak, Dex)
  are verified against the issuer's JWKS (``OIDC_ISSUER``, ``OIDC_AUDIENCE``); the role
  comes from ``OIDC_ROLE_CLAIM`` or, if absent, from our ``users`` table.

Either way the API only ever trusts ``user_id`` / ``role`` taken from a *verified* token -
never from the request body.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from functools import lru_cache

import jwt

from app.config import Settings
from app.oidc_local import get_local_issuer

DEMO_ISSUER = "retiq-demo"
DEMO_AUDIENCE = "retiq-api"
_ROLES = {"customer", "supervisor"}


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class Principal:
    user_id: str
    role: str


def _demo_key(settings: Settings) -> str:
    key = settings.session_signing_key
    if not key or len(key) < 32:
        raise AuthError("SESSION_SIGNING_KEY must be set (>= 32 chars) for demo auth")
    return key


def issue_demo_token(settings: Settings, user_id: str, role: str) -> str:
    if not settings.demo_auth:
        raise AuthError("demo login disabled")
    if role not in _ROLES:
        raise AuthError("unknown role")
    now = int(time.time())
    claims = {
        "iss": DEMO_ISSUER, "aud": DEMO_AUDIENCE, "sub": user_id, "role": role,
        "iat": now, "exp": now + settings.session_ttl_s, "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, _demo_key(settings), algorithm="HS256")


@lru_cache(maxsize=4)
def _jwks_client(issuer: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(issuer.rstrip("/") + "/.well-known/jwks.json", cache_keys=True)


def issue_login_token(settings: Settings, user_id: str, role: str) -> str:
    """Token for a synthetic user: demo HS256 JWT, or RS256 from the local OIDC issuer."""
    if settings.local_oidc:
        if role not in _ROLES:
            raise AuthError("unknown role")
        return get_local_issuer(settings).issue(user_id, role)
    return issue_demo_token(settings, user_id, role)


def verify_token(settings: Settings, token: str, role_lookup=None) -> Principal:
    """Verify a bearer token and return the principal. Raises ``AuthError``."""
    if not token:
        raise AuthError("missing token")
    try:
        if settings.demo_auth:
            claims = jwt.decode(
                token, _demo_key(settings), algorithms=["HS256"],
                audience=DEMO_AUDIENCE, issuer=DEMO_ISSUER,
                options={"require": ["exp", "iat", "sub"]},
            )
        elif settings.local_oidc:
            claims = get_local_issuer(settings).verify(token)
        elif settings.auth_mode == "oidc":
            if not settings.oidc_issuer or not settings.oidc_audience:
                raise AuthError("OIDC_ISSUER / OIDC_AUDIENCE not configured")
            key = _jwks_client(settings.oidc_issuer).get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token, key, algorithms=["RS256", "ES256"],
                audience=settings.oidc_audience, issuer=settings.oidc_issuer,
                options={"require": ["exp", "iat", "sub"]},
            )
        else:
            raise AuthError("unknown AUTH_MODE")
    except AuthError:
        raise
    except jwt.PyJWTError as exc:
        raise AuthError(type(exc).__name__) from None

    user_id = str(claims["sub"])
    role = claims.get("role") if settings.demo_auth else claims.get(settings.oidc_role_claim)
    if isinstance(role, list):  # e.g. groups / roles arrays
        role = "supervisor" if "supervisor" in role else ("customer" if "customer" in role else None)
    if role not in _ROLES and role_lookup is not None:
        role = role_lookup(user_id)
    if role not in _ROLES:
        raise AuthError("no valid role")
    return Principal(user_id=user_id, role=role)

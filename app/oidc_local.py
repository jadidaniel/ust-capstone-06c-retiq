"""Local, file-based OpenID Connect issuer (``AUTH_MODE=oidc_local``).

A self-contained stand-in for a real identity provider (Entra ID, Auth0, Keycloak ...):

* an RSA-2048 signing key is kept in a PEM file (``OIDC_LOCAL_KEY_PATH``, git-ignored) and is
  generated on first start with owner-only permissions;
* the public half is published as a standard JWKS and discovery document, so switching to a
  real provider later only means setting ``AUTH_MODE=oidc`` and ``OIDC_ISSUER``;
* users come from the ``users`` table (seeded from ``data/seed_data.json``); there are no
  passwords because every account is synthetic.

Tokens are RS256 JWTs carrying ``iss``, ``aud``, ``sub``, ``iat``, ``exp``, ``jti`` and the role
claim. The API only ever trusts ``user_id`` / ``role`` from a verified token.
"""

from __future__ import annotations

import base64
import hashlib
import os
import time
import uuid
from functools import lru_cache
from pathlib import Path

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

DEFAULT_ISSUER = "http://localhost:8000"
DEFAULT_AUDIENCE = "retiq-api"


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _int_b64u(n: int) -> str:
    return _b64u(n.to_bytes((n.bit_length() + 7) // 8, "big"))


class LocalIssuer:
    def __init__(self, key_path: Path, issuer: str, audience: str, role_claim: str, ttl_s: int) -> None:
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self.role_claim = role_claim
        self.ttl_s = ttl_s
        self._private = self._load_or_create(Path(key_path))
        self._public = self._private.public_key()
        pub = self._public.public_numbers()
        self.kid = hashlib.sha256((_int_b64u(pub.n) + _int_b64u(pub.e)).encode()).hexdigest()[:16]

    @staticmethod
    def _load_or_create(path: Path) -> rsa.RSAPrivateKey:
        if path.exists():
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
            if not isinstance(key, rsa.RSAPrivateKey):
                raise ValueError("OIDC local key must be an RSA private key")
            return key
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        try:
            os.chmod(path, 0o600)  # best effort; ignored on Windows
        except OSError:
            pass
        return key

    # -- discovery documents ------------------------------------------------ #
    def jwks(self) -> dict:
        pub = self._public.public_numbers()
        return {"keys": [{"kty": "RSA", "use": "sig", "alg": "RS256", "kid": self.kid,
                          "n": _int_b64u(pub.n), "e": _int_b64u(pub.e)}]}

    def discovery(self) -> dict:
        return {
            "issuer": self.issuer,
            "jwks_uri": f"{self.issuer}/.well-known/jwks.json",
            "id_token_signing_alg_values_supported": ["RS256"],
            "subject_types_supported": ["public"],
            "response_types_supported": ["id_token"],
            "claims_supported": ["iss", "aud", "sub", "iat", "exp", "jti", self.role_claim],
        }

    # -- tokens ------------------------------------------------------------- #
    def issue(self, user_id: str, role: str) -> str:
        now = int(time.time())
        claims = {"iss": self.issuer, "aud": self.audience, "sub": user_id, self.role_claim: role,
                  "iat": now, "exp": now + self.ttl_s, "jti": uuid.uuid4().hex}
        return jwt.encode(claims, self._private, algorithm="RS256", headers={"kid": self.kid})

    def verify(self, token: str) -> dict:
        return jwt.decode(
            token, self._public, algorithms=["RS256"], audience=self.audience, issuer=self.issuer,
            options={"require": ["exp", "iat", "sub"]},
        )


@lru_cache(maxsize=4)
def _build(key_path: str, issuer: str, audience: str, role_claim: str, ttl_s: int) -> LocalIssuer:
    return LocalIssuer(Path(key_path), issuer, audience, role_claim, ttl_s)


def get_local_issuer(settings) -> LocalIssuer:
    return _build(str(settings.oidc_key_path), settings.oidc_issuer or DEFAULT_ISSUER,
                  settings.oidc_audience or DEFAULT_AUDIENCE, settings.oidc_role_claim, settings.session_ttl_s)

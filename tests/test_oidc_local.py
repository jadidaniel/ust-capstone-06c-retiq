"""Local file-based OpenID Connect issuer (AUTH_MODE=oidc_local)."""

from __future__ import annotations

import time

import jwt
import pytest

from app.config import get_settings
from app.oidc_local import LocalIssuer


@pytest.fixture
def oidc_client(client, monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_MODE", "oidc_local")
    monkeypatch.setenv("OIDC_LOCAL_KEY_PATH", str(tmp_path / "oidc" / "key.pem"))
    client.app.state.container.settings = get_settings()
    return client


def _login(client, user_id):
    r = client.post("/api/v1/auth/demo-login", json={"user_id": user_id})
    assert r.status_code == 200, r.text
    return r.json()


def test_login_issues_rs256_token_with_kid(oidc_client):
    body = _login(oidc_client, "CUST-001")
    header = jwt.get_unverified_header(body["access_token"])
    assert header["alg"] == "RS256" and header["kid"]
    assert body["role"] == "customer"


def test_discovery_and_jwks_published(oidc_client):
    disc = oidc_client.get("/.well-known/openid-configuration").json()
    jwks = oidc_client.get("/.well-known/jwks.json").json()
    assert disc["jwks_uri"].endswith("/.well-known/jwks.json")
    key = jwks["keys"][0]
    assert key["kty"] == "RSA" and "d" not in key  # public half only
    token = _login(oidc_client, "CUST-001")["access_token"]
    assert jwt.get_unverified_header(token)["kid"] == key["kid"]


def test_token_authorises_api_and_role_is_enforced(oidc_client):
    cust = {"Authorization": f"Bearer {_login(oidc_client, 'CUST-001')['access_token']}"}
    sup = {"Authorization": f"Bearer {_login(oidc_client, 'SUP-01')['access_token']}"}
    assert oidc_client.get("/api/v1/orders", headers=cust).status_code == 200
    assert oidc_client.get("/api/v1/hitl/pending", headers=cust).status_code == 403
    assert oidc_client.get("/api/v1/hitl/pending", headers=sup).status_code == 200


def test_token_from_another_key_is_rejected(oidc_client, tmp_path):
    s = get_settings()
    other = LocalIssuer(tmp_path / "other.pem", s.oidc_issuer or "http://localhost:8000",
                        s.oidc_audience or "retiq-api", s.oidc_role_claim, 60)
    forged = other.issue("SUP-01", "supervisor")
    assert oidc_client.get("/api/v1/hitl/pending", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


def test_expired_and_wrong_audience_rejected(oidc_client, tmp_path):
    s = get_settings()
    issuer = LocalIssuer(tmp_path / "oidc" / "key.pem", "http://localhost:8000", "retiq-api", "role", 60)
    expired = jwt.encode({"iss": issuer.issuer, "aud": issuer.audience, "sub": "CUST-001", "role": "customer",
                          "iat": int(time.time()) - 120, "exp": int(time.time()) - 60}, issuer._private, algorithm="RS256")
    wrong_aud = jwt.encode({"iss": issuer.issuer, "aud": "someone-else", "sub": "CUST-001", "role": "customer",
                            "iat": int(time.time()), "exp": int(time.time()) + 60}, issuer._private, algorithm="RS256")
    for tok in (expired, wrong_aud):
        assert oidc_client.get("/api/v1/orders", headers={"Authorization": f"Bearer {tok}"}).status_code == 401


def test_key_file_is_created_and_reused(tmp_path):
    path = tmp_path / "k" / "key.pem"
    a = LocalIssuer(path, "http://x", "aud", "role", 60)
    assert path.exists()
    b = LocalIssuer(path, "http://x", "aud", "role", 60)
    assert a.kid == b.kid


def test_discovery_is_404_in_demo_mode(client):
    assert client.get("/.well-known/jwks.json").status_code == 404

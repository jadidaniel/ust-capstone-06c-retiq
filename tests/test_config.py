"""GUARDRAILS_MODE and production start-up checks (fail closed)."""

from __future__ import annotations

import pytest

from app.config import ConfigError, check_settings, get_settings
from app.container import build

STRONG = "p" * 40  # synthetic test key


def test_default_mode_is_full_and_shown_on_healthz(client):
    body = client.get("/healthz").json()
    assert body["guardrails_mode"] == "FULL" and body["auth_mode"] == "demo"


@pytest.mark.parametrize("mode", ["OFF", "NONE", "LITE", "disabled"])
def test_unknown_mode_refuses_to_start(env, monkeypatch, mode):
    monkeypatch.setenv("GUARDRAILS_MODE", mode)
    with pytest.raises(ConfigError, match="GUARDRAILS_MODE"):
        build()


def test_mode_is_case_insensitive(env, monkeypatch):
    monkeypatch.setenv("GUARDRAILS_MODE", " full ")
    assert get_settings().guardrails_mode == "FULL"
    check_settings(get_settings())


def test_full_production_rejects_demo_settings(env, monkeypatch):
    monkeypatch.setenv("GUARDRAILS_MODE", "FULL_PRODUCTION")
    monkeypatch.setenv("AUTH_MODE", "demo")  # conftest OBO key is also shorter than 32 chars
    with pytest.raises(ConfigError) as exc:
        build()
    msg = str(exc.value)
    assert "AUTH_MODE=demo" in msg and "OBO_SIGNING_KEY" in msg
    assert "test-obo-signing-key" not in msg  # never echo secrets


def test_full_production_oidc_needs_issuer_and_audience(env, monkeypatch):
    monkeypatch.setenv("GUARDRAILS_MODE", "FULL_PRODUCTION")
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("OBO_SIGNING_KEY", STRONG)
    monkeypatch.delenv("OIDC_ISSUER", raising=False)
    with pytest.raises(ConfigError, match="OIDC_ISSUER"):
        check_settings(get_settings())


def test_full_production_starts_with_local_oidc(env, monkeypatch, tmp_path):
    monkeypatch.setenv("GUARDRAILS_MODE", "FULL_PRODUCTION")
    monkeypatch.setenv("AUTH_MODE", "oidc_local")
    monkeypatch.setenv("OIDC_LOCAL_KEY_PATH", str(tmp_path / "oidc" / "key.pem"))
    monkeypatch.setenv("OBO_SIGNING_KEY", STRONG)
    c = build()
    assert c.settings.guardrails_mode == "FULL_PRODUCTION" and c.policy.healthy

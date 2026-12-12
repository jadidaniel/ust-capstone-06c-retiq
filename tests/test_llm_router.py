"""LLM router tests: all providers are mocked, no network."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
import pytest

from app import llm_router as r

MSGS = [{"role": "user", "content": "Where is my order ORD-1001?"}]


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_MODEL", "test-model")
    for name in ("INTENT_MODEL", "RESOLUTION_MODEL", "LLM_PROXY_URL", "OLLAMA_URL", "LLM_FORCE_LOCAL", "EGRESS_ALLOWLIST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CB_FAILURE_THRESHOLD", "3")
    r.breaker.reset()
    r.ollama_breaker.reset()
    r.simulate_outage(False)
    yield
    r.breaker.reset()
    r.ollama_breaker.reset()
    r.simulate_outage(False)


def fake_anthropic(monkeypatch, *, text="claude says hi", error=None):
    captured = {"calls": 0}

    class Client:
        def __init__(self, **kw):
            captured.update(kw)
            self.messages = SimpleNamespace(create=self._create)

        def _create(self, **kw):
            captured["calls"] += 1
            captured["request"] = kw
            if error:
                raise error
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)])

    monkeypatch.setattr(r.anthropic, "Anthropic", Client)
    return captured


def fake_ollama(monkeypatch, *, text="ollama says hi", error=None, embeddings=None):
    seen = {}

    def post(url, json=None, timeout=None):
        seen["url"], seen["json"] = url, json
        if error:
            raise error
        body = {"embeddings": embeddings} if embeddings is not None else {"message": {"content": text}}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)

    monkeypatch.setattr(r.httpx, "post", post)
    return seen


def test_claude_primary_uses_proxy_and_env_config(monkeypatch):
    seen = fake_anthropic(monkeypatch)
    res = r.chat(MSGS, system="be brief")
    assert (res.provider, res.model, res.fallback_used) == ("claude", "test-model", False)
    assert seen["base_url"] == "https://llmproxy.ustrnd.com/" and seen["api_key"] == "test-key"
    assert seen["request"]["model"] == "test-model" and seen["request"]["system"] == "be brief"


def test_per_purpose_model_override(monkeypatch):
    seen = fake_anthropic(monkeypatch)
    monkeypatch.setenv("INTENT_MODEL", "fast-model")
    assert r.chat(MSGS, purpose="intent").model == "fast-model"
    assert seen["request"]["model"] == "fast-model"
    assert r.chat(MSGS, purpose="resolution").model == "test-model"  # falls back to ANTHROPIC_MODEL


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("x"), httpx.ReadTimeout("x"), RuntimeError("boom")],
)
def test_falls_back_to_ollama_on_any_error(monkeypatch, error):
    fake_anthropic(monkeypatch, error=error)
    fake_ollama(monkeypatch)
    res = r.chat(MSGS)
    assert res.provider == "ollama" and res.fallback_used
    assert res.fallback_reason == type(error).__name__


def test_falls_back_when_not_configured(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    fake_ollama(monkeypatch)
    res = r.chat(MSGS)
    assert res.provider == "ollama" and res.fallback_reason == "_NotConfiguredError"


def test_circuit_breaker_opens_and_skips_claude(monkeypatch):
    seen = fake_anthropic(monkeypatch, error=httpx.ConnectError("down"))
    fake_ollama(monkeypatch)
    for _ in range(3):
        r.chat(MSGS)
    assert r.breaker.state() == "open" and seen["calls"] == 3
    res = r.chat(MSGS)
    assert res.fallback_reason == "_CircuitOpenError" and seen["calls"] == 3  # Claude not called


def test_simulated_outage_and_force_local(monkeypatch):
    seen = fake_anthropic(monkeypatch)
    fake_ollama(monkeypatch)
    r.simulate_outage(True)
    assert r.chat(MSGS).provider == "ollama" and seen["calls"] == 0
    r.simulate_outage(False)
    monkeypatch.setenv("LLM_FORCE_LOCAL", "true")
    assert r.chat(MSGS).provider == "ollama" and seen["calls"] == 0
    assert r.status()["force_local"] is True


def test_egress_allowlist_blocks_unknown_endpoint(monkeypatch):
    fake_anthropic(monkeypatch)
    fake_ollama(monkeypatch)
    monkeypatch.setenv("LLM_PROXY_URL", "https://evil.example.test/")
    res = r.chat(MSGS)
    assert res.provider == "ollama" and res.fallback_reason == "EgressDeniedError"
    monkeypatch.setenv("OLLAMA_URL", "http://attacker.example.test/api/chat")
    with pytest.raises(r.LLMUnavailableError):
        r.chat(MSGS)


def test_raises_when_both_fail_and_never_logs_prompt(monkeypatch, caplog):
    fake_anthropic(monkeypatch, error=RuntimeError("secret prompt text"))
    fake_ollama(monkeypatch, error=httpx.ConnectError("down"))
    with caplog.at_level(logging.DEBUG), pytest.raises(r.LLMUnavailableError):
        r.chat([{"role": "user", "content": "my private question"}])
    assert "private question" not in caplog.text and "secret prompt text" not in caplog.text


def test_rejects_bad_messages():
    for bad in ([], [{"role": "system", "content": "x"}], [{"role": "user", "content": " "}]):
        with pytest.raises(ValueError):
            r.chat(bad)


def test_embed_uses_local_ollama(monkeypatch):
    seen = fake_ollama(monkeypatch, embeddings=[[0.1, 0.2], [0.3, 0.4]])
    assert r.embed(["a", "b"]) == [[0.1, 0.2], [0.3, 0.4]]
    assert seen["url"].endswith("/api/embed") and seen["json"]["model"] == "nomic-embed-text"


def test_embed_raises_when_ollama_down(monkeypatch):
    fake_ollama(monkeypatch, error=httpx.ConnectError("down"))
    with pytest.raises(r.LLMUnavailableError):
        r.embed(["a"])


def test_ollama_breaker_fails_fast_when_both_down(monkeypatch):
    fake_anthropic(monkeypatch, error=httpx.ConnectError("down"))
    calls = {"n": 0}

    def post(url, json=None, timeout=None):
        calls["n"] += 1
        raise httpx.ConnectError("down")

    monkeypatch.setattr(r.httpx, "post", post)
    for _ in range(5):
        with pytest.raises(r.LLMUnavailableError):
            r.chat(MSGS)
    assert calls["n"] == 3 and r.status()["ollama_breaker"] == "open"

"""LLM router tests: all providers are mocked, no network."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import httpx
import pytest

from app import llm_router as r

MSGS = [{"role": "user", "content": "How much should I save?"}]


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_MODEL", "test-model")


def fake_anthropic(monkeypatch, *, text="claude says hi", error=None):
    captured = {}

    class Client:
        def __init__(self, **kw):
            captured.update(kw)
            self.messages = SimpleNamespace(create=self._create)

        def _create(self, **kw):
            captured["request"] = kw
            if error:
                raise error
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)])

    monkeypatch.setattr(r.anthropic, "Anthropic", Client)
    return captured


def fake_ollama(monkeypatch, *, text="ollama says hi", error=None):
    def post(url, json=None, timeout=None):
        if error:
            raise error
        return SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {"message": {"content": text}}
        )

    monkeypatch.setattr(r.httpx, "post", post)


def test_claude_primary_uses_proxy_and_env_config(monkeypatch):
    seen = fake_anthropic(monkeypatch)
    res = r.chat(MSGS, system="be brief")
    assert (res.provider, res.model, res.fallback_used) == ("claude", "test-model", False)
    assert seen["base_url"] == "https://llmproxy.ustrnd.com/" and seen["api_key"] == "test-key"
    assert seen["request"]["model"] == "test-model" and seen["request"]["system"] == "be brief"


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

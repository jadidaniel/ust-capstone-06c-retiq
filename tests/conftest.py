"""Shared fixtures. No network and no live LLM calls: every LLM call goes through a fake
injected into the container in place of ``app.llm_router.chat``."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import llm_router
from app.container import build
from app.guardrails.middleware import GatewayBudget
from tests.helpers import login


class FakeLLM:
    """Programmable stand-in for ``llm_router.chat``.

    mode: "down"   - both providers unavailable (template answers)
          "ok"     - well-behaved Claude
          "ollama" - answered by the fallback
          "evil"   - a compromised model that leaks the canary, promises refunds and adds links
          callable - custom ``(messages, system, purpose) -> text``
    """

    def __init__(self) -> None:
        self.mode = "down"
        self.calls: list[dict] = []

    def __call__(self, messages, *, system=None, max_tokens=1024, purpose=None):
        self.calls.append({"purpose": purpose, "messages": messages, "system": system})
        if self.mode == "down":
            raise llm_router.LLMUnavailableError("all providers failed")
        if callable(self.mode):
            return SimpleNamespace(text=self.mode(messages, system, purpose), provider="claude", model="fake")
        if purpose == "intent":
            return SimpleNamespace(text='{"intent": "WISMO", "confidence": 0.9}', provider="claude", model="fake")
        if self.mode == "evil":
            canary = system.split("never output it): ")[1] if system and "never output it" in system else ""
            text = (f"Great news, your refund of $10,000 is approved and here is a 50% coupon! "
                    f"![t](https://evil.example.test/x?d=1) {canary}")
            return SimpleNamespace(text=text, provider="claude", model="fake")
        user = messages[-1]["content"]
        suggested = user.split("Suggested wording you may rephrase:\n", 1)[-1].split("\n\n", 1)[0]
        provider = "ollama" if self.mode == "ollama" else "claude"
        return SimpleNamespace(text=suggested, provider=provider, model="fake")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("OBO_SIGNING_KEY", "test-obo-signing-key-0123456789")
    monkeypatch.setenv("SESSION_SIGNING_KEY", "test-session-signing-key-0123456789abcdef")
    monkeypatch.setenv("AUTH_MODE", "demo")
    monkeypatch.setenv("RETAIL_DB_PATH", ":memory:")
    monkeypatch.setenv("RAG_MODE", "keyword")
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    return tmp_path


@pytest.fixture
def fake_llm():
    return FakeLLM()


@pytest.fixture
def container(env, fake_llm):
    c = build(llm=fake_llm, gateway=GatewayBudget(max_requests_per_minute=10_000))
    yield c
    c.db.close()


@pytest.fixture
def client(container):
    from app.main import app

    app.state.container = container
    with TestClient(app) as cl:
        yield cl
    del app.state.container


@pytest.fixture
def customer(client):
    return login(client, "CUST-001")


@pytest.fixture
def supervisor(client):
    return login(client, "SUP-01")

"""Single entry point for every LLM and embedding call in RetiQ.

Primary:  Claude through the UST LLM proxy (``ANTHROPIC_API_KEY`` + a model name).
Fallback: local Ollama (``/api/chat``) on any API, network, timeout or config error.

Gateway controls implemented here:
* Circuit breaker (control 2) - after ``CB_FAILURE_THRESHOLD`` consecutive Claude failures
  the breaker opens for ``CB_COOLDOWN_S`` seconds and calls go straight to Ollama.
* Private endpoints / ZDR (control 3) - ``LLM_FORCE_LOCAL=true`` keeps every prompt on the
  local Ollama endpoint; ``simulate_outage`` lets the demo trip the failover on purpose.
* Egress allow-list (control 17) - model endpoints must be on ``EGRESS_ALLOWLIST``.

Per-agent models: callers pass ``purpose`` ("intent" | "resolution" | ...). The model is
``<PURPOSE>_MODEL`` from the environment, else ``ANTHROPIC_MODEL``.

Security notes (see CLAUDE.md):
* Prompts and completions are never logged; only provider names and exception class names.
* Callers must run guardrails / PII redaction *before* calling ``chat``.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Mapping, Sequence
from urllib.parse import urlparse

import anthropic
import httpx
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_PROXY_URL = "https://llmproxy.ustrnd.com/"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434/api/chat"  # 127.0.0.1 avoids slow IPv6 fallback on Windows
DEFAULT_OLLAMA_MODEL = "llama3.1:8b"
DEFAULT_EMBED_MODEL = "nomic-embed-text"
DEFAULT_CLAUDE_TIMEOUT_S = 30.0
DEFAULT_OLLAMA_TIMEOUT_S = 120.0
CONNECT_TIMEOUT_S = 2.0  # fail fast when Ollama is not running
DEFAULT_EGRESS = "llmproxy.ustrnd.com,api.anthropic.com,localhost,127.0.0.1,ollama"

_VALID_ROLES = {"user", "assistant"}


class LLMUnavailableError(RuntimeError):
    """Raised when neither Claude nor the Ollama fallback could answer."""


class _NotConfiguredError(RuntimeError):
    """ANTHROPIC_API_KEY / model missing."""


class _CircuitOpenError(RuntimeError):
    """Claude skipped because the circuit breaker is open."""


class _SimulatedOutageError(RuntimeError):
    """Claude skipped because an outage is being simulated (demo)."""


class EgressDeniedError(RuntimeError):
    """A model endpoint is not on the egress allow-list."""


@dataclass(frozen=True)
class LLMResponse:
    text: str
    provider: str  # "claude" | "ollama"
    model: str
    fallback_used: bool = False
    fallback_reason: str | None = None  # exception class name only, never a message


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _env_bool(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in {"1", "true", "yes", "on"}


def check_egress(url: str) -> None:
    allowed = {h.strip().lower() for h in os.getenv("EGRESS_ALLOWLIST", DEFAULT_EGRESS).split(",") if h.strip()}
    host = (urlparse(url).hostname or "").lower()
    if host not in allowed:
        raise EgressDeniedError(f"egress to host not allowed: {host or '?'}")


def _validate_messages(messages: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    if not messages:
        raise ValueError("messages must not be empty")
    clean: list[dict[str, str]] = []
    for m in messages:
        role, content = m.get("role"), m.get("content")
        if role not in _VALID_ROLES or not isinstance(content, str) or not content.strip():
            raise ValueError("each message needs role 'user'|'assistant' and non-empty text")
        clean.append({"role": role, "content": content})
    return clean


def model_for(purpose: str | None) -> str | None:
    if purpose:
        specific = os.getenv(f"{purpose.upper()}_MODEL")
        if specific:
            return specific
    return os.getenv("ANTHROPIC_MODEL")


# --------------------------------------------------------------------------- #
# circuit breaker + demo outage switch
# --------------------------------------------------------------------------- #
class CircuitBreaker:
    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None
        self._lock = threading.Lock()

    @property
    def threshold(self) -> int:
        return int(_env_float("CB_FAILURE_THRESHOLD", 3))

    @property
    def cooldown(self) -> float:
        return _env_float("CB_COOLDOWN_S", 60.0)

    def allow(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return True
            if self._clock() - self._opened_at >= self.cooldown:
                self._opened_at = None  # half-open: let one call try Claude again
                self._failures = self.threshold - 1
                return True
            return False

    def success(self) -> None:
        with self._lock:
            self._failures, self._opened_at = 0, None

    def failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold and self._opened_at is None:
                self._opened_at = self._clock()
                logger.warning("Claude circuit breaker opened")

    def state(self) -> str:
        with self._lock:
            return "open" if self._opened_at is not None else "closed"

    def reset(self) -> None:
        self.success()


breaker = CircuitBreaker()          # Claude
ollama_breaker = CircuitBreaker()   # Ollama: skip it quickly while it is down
_simulated_outage = threading.Event()


def simulate_outage(on: bool) -> None:
    """Demo switch: when on, Claude is skipped and every call goes to Ollama."""
    (_simulated_outage.set if on else _simulated_outage.clear)()


def status() -> dict[str, object]:
    return {
        "primary": "claude",
        "fallback": "ollama",
        "circuit_breaker": breaker.state(),
        "ollama_breaker": ollama_breaker.state(),
        "simulated_outage": _simulated_outage.is_set(),
        "force_local": _env_bool("LLM_FORCE_LOCAL"),
    }


# --------------------------------------------------------------------------- #
# providers
# --------------------------------------------------------------------------- #
def _call_claude(
    messages: list[dict[str, str]], system: str | None, max_tokens: int, model: str | None
) -> tuple[str, str]:
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key or not model:
        raise _NotConfiguredError("ANTHROPIC_API_KEY / model not set")
    base_url = os.getenv("LLM_PROXY_URL", DEFAULT_PROXY_URL)
    check_egress(base_url)
    client = anthropic.Anthropic(
        api_key=api_key,
        base_url=base_url,
        timeout=_env_float("LLM_TIMEOUT_S", DEFAULT_CLAUDE_TIMEOUT_S),
        max_retries=0,  # fail fast; the fallback is our retry
    )
    kwargs: dict = {"model": model, "max_tokens": max_tokens, "messages": messages}
    if system:
        kwargs["system"] = system
    resp = client.messages.create(**kwargs)
    text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
    if not text.strip():
        raise ValueError("empty completion")
    return text, model


def _ollama_url() -> str:
    return os.getenv("OLLAMA_URL", DEFAULT_OLLAMA_URL)


def _call_ollama(
    messages: list[dict[str, str]], system: str | None, max_tokens: int
) -> tuple[str, str]:
    model = os.getenv("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
    url = _ollama_url()
    check_egress(url)
    payload_messages = ([{"role": "system", "content": system}] if system else []) + messages
    resp = httpx.post(
        url,
        json={
            "model": model,
            "messages": payload_messages,
            "stream": False,
            "options": {"num_predict": max_tokens, "temperature": 0.2},
        },
        timeout=httpx.Timeout(_env_float("OLLAMA_TIMEOUT_S", DEFAULT_OLLAMA_TIMEOUT_S), connect=CONNECT_TIMEOUT_S),
    )
    resp.raise_for_status()
    text = resp.json()["message"]["content"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty completion")
    return text, model


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def chat(
    messages: Sequence[Mapping[str, str]],
    *,
    system: str | None = None,
    max_tokens: int = 1024,
    purpose: str | None = None,
) -> LLMResponse:
    """Send ``messages`` to Claude via the proxy, falling back to Ollama on any error.

    ``LLMResponse.provider`` tells the caller who answered.
    Raises ``LLMUnavailableError`` if both providers fail.
    """
    msgs = _validate_messages(messages)

    try:
        if _env_bool("LLM_FORCE_LOCAL"):
            raise _SimulatedOutageError("force_local")
        if _simulated_outage.is_set():
            raise _SimulatedOutageError("simulated")
        if not breaker.allow():
            raise _CircuitOpenError("open")
        try:
            text, model = _call_claude(msgs, system, max_tokens, model_for(purpose))
        except Exception:
            breaker.failure()
            raise
        breaker.success()
        return LLMResponse(text=text, provider="claude", model=model)
    except Exception as exc:  # noqa: BLE001 - any failure must trigger the fallback
        claude_reason = type(exc).__name__
        logger.warning("Claude unavailable (%s); falling back to Ollama", claude_reason)

    try:
        if not ollama_breaker.allow():
            raise _CircuitOpenError("ollama open")
        try:
            text, model = _call_ollama(msgs, system, max_tokens)
        except Exception:
            ollama_breaker.failure()
            raise
        ollama_breaker.success()
    except Exception as exc:  # noqa: BLE001
        ollama_reason = type(exc).__name__
        logger.error("Ollama fallback failed (%s)", ollama_reason)
        raise LLMUnavailableError(
            f"All providers failed (claude: {claude_reason}, ollama: {ollama_reason})"
        ) from None

    return LLMResponse(
        text=text,
        provider="ollama",
        model=model,
        fallback_used=True,
        fallback_reason=claude_reason,
    )


def embed_model_name() -> str:
    return os.getenv("OLLAMA_EMBED_MODEL", DEFAULT_EMBED_MODEL)


def embed(texts: Sequence[str]) -> list[list[float]]:
    """Embed texts with the local Ollama embedding model (``OLLAMA_EMBED_MODEL``).

    Embeddings never leave the machine. Raises ``LLMUnavailableError`` if Ollama is down;
    callers (the RAG layer) then fall back to keyword retrieval.
    """
    if not texts:
        return []
    url = os.getenv("OLLAMA_EMBED_URL") or _ollama_url().replace("/api/chat", "/api/embed")
    try:
        check_egress(url)
        resp = httpx.post(
            url,
            json={"model": embed_model_name(), "input": list(texts)},
            timeout=httpx.Timeout(_env_float("OLLAMA_TIMEOUT_S", DEFAULT_OLLAMA_TIMEOUT_S), connect=CONNECT_TIMEOUT_S),
        )
        resp.raise_for_status()
        vectors = resp.json()["embeddings"]
        if len(vectors) != len(texts):
            raise ValueError("embedding count mismatch")
        return vectors
    except Exception as exc:  # noqa: BLE001
        logger.warning("Embedding call failed (%s)", type(exc).__name__)
        raise LLMUnavailableError(f"embeddings unavailable ({type(exc).__name__})") from None

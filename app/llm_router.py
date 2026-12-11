"""Single entry point for every LLM call in RetiQ.

Primary:  Claude through the UST LLM proxy (``ANTHROPIC_API_KEY`` / ``ANTHROPIC_MODEL``).
Fallback: local Ollama (``/api/chat``) on any API, network, timeout or config error.

Security notes (see CLAUDE.md):
* Prompts and completions are never logged; only provider names and exception
  class names are.
* Callers must run guardrails / PII redaction *before* calling ``chat``.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Mapping, Sequence

import anthropic
import httpx
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_PROXY_URL = "https://llmproxy.ustrnd.com/"
DEFAULT_OLLAMA_URL = "http://localhost:11434/api/chat"
DEFAULT_OLLAMA_MODEL = "llama3.1"
DEFAULT_CLAUDE_TIMEOUT_S = 30.0
DEFAULT_OLLAMA_TIMEOUT_S = 120.0

_VALID_ROLES = {"user", "assistant"}


class LLMUnavailableError(RuntimeError):
    """Raised when neither Claude nor the Ollama fallback could answer."""


class _NotConfiguredError(RuntimeError):
    """ANTHROPIC_API_KEY / ANTHROPIC_MODEL missing."""


@dataclass(frozen=True)
class LLMResponse:
    text: str
    provider: str  # "claude" | "ollama"
    model: str
    fallback_used: bool = False
    fallback_reason: str | None = None  # exception class name only, never a message


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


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


def _call_claude(
    messages: list[dict[str, str]], system: str | None, max_tokens: int
) -> tuple[str, str]:
    api_key = os.getenv("ANTHROPIC_API_KEY")
    model = os.getenv("ANTHROPIC_MODEL")
    if not api_key or not model:
        raise _NotConfiguredError("ANTHROPIC_API_KEY / ANTHROPIC_MODEL not set")

    client = anthropic.Anthropic(
        api_key=api_key,
        base_url=os.getenv("LLM_PROXY_URL", DEFAULT_PROXY_URL),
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


def _call_ollama(
    messages: list[dict[str, str]], system: str | None, max_tokens: int
) -> tuple[str, str]:
    model = os.getenv("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
    payload_messages = ([{"role": "system", "content": system}] if system else []) + messages
    resp = httpx.post(
        os.getenv("OLLAMA_URL", DEFAULT_OLLAMA_URL),
        json={
            "model": model,
            "messages": payload_messages,
            "stream": False,
            "options": {"num_predict": max_tokens},
        },
        timeout=_env_float("OLLAMA_TIMEOUT_S", DEFAULT_OLLAMA_TIMEOUT_S),
    )
    resp.raise_for_status()
    text = resp.json()["message"]["content"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty completion")
    return text, model


def chat(
    messages: Sequence[Mapping[str, str]],
    *,
    system: str | None = None,
    max_tokens: int = 1024,
) -> LLMResponse:
    """Send ``messages`` to Claude via the proxy, falling back to Ollama on any error.

    ``LLMResponse.provider`` tells the caller who answered.
    Raises ``LLMUnavailableError`` if both providers fail.
    """
    msgs = _validate_messages(messages)

    try:
        text, model = _call_claude(msgs, system, max_tokens)
        return LLMResponse(text=text, provider="claude", model=model)
    except Exception as exc:  # noqa: BLE001 - any failure must trigger the fallback
        claude_reason = type(exc).__name__
        logger.warning("Claude call failed (%s); falling back to Ollama", claude_reason)

    try:
        text, model = _call_ollama(msgs, system, max_tokens)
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

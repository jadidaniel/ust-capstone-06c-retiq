# CLAUDE.md — RetiQ

Project rules for Claude Code. These are strict; do not bypass them.

## Layout

- `app/` — FastAPI backend; `app/agents/` agent logic; `app/guardrails/` input/output safety checks
- `app/llm_router.py` — the single entry point for all LLM calls
- `data/` — local datasets / DuckDB files (synthetic or anonymized only)
- `tests/` — pytest suite
- `ui/` — Streamlit front end
- `.claude/skills/`, `.claude/commands/` — project skills and slash commands

## Security rules (strict)

1. **Never log real PII or secrets.** This covers names, emails, phone numbers, government IDs, account/card numbers, API keys and tokens. Log only redacted or synthetic values, and never put raw prompts or responses containing user data in logs, exceptions or test output.
2. **Secrets live in `.env` only** (loaded via `python-dotenv`). Never hardcode them, commit `.env`, or echo them. Keep `.env` in `.gitignore` and maintain a `.env.example` with placeholders.
3. **Use synthetic or anonymized data** in `data/`, tests and fixtures. Never commit real customer data.
4. **Run guardrails** (`app/guardrails/`) on inputs before they reach an LLM and on outputs before they reach the user.
5. **No sensitive data in URLs or query strings.**

## LLM routing

- **Every LLM call must go through `app/llm_router.py`.** Never import `anthropic` or call Ollama/HTTP model endpoints directly from agents, routes or UI code.
- The router uses **Claude (Anthropic) as primary** and **Ollama as fallback** (via `httpx`) when Claude errors, times out or is unavailable.
- Redact PII before sending a prompt to any provider; the fallback must apply the same guardrails as the primary.

## Testing and commits

- **Run `pytest` before every commit**; all tests must pass. Do not commit with failing or skipped-to-hide tests.
- New code in `app/` needs tests in `tests/`. LLM calls in tests must be mocked through the router — no live API calls.
- Keep commits focused, and never use `--no-verify` to skip hooks.

## Stack

Python, FastAPI + uvicorn (API), Streamlit (UI), DuckDB (data), anthropic + httpx (LLM), pytest (tests), python-dotenv (config).

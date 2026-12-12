"""Claude Code PostToolUse hook - PII leak guard (spec: "PostToolUse strips any leaked customer PII").

A hook cannot rewrite a tool result after the fact, so when a result from the order tools
contains PII (emails, phone numbers, card / ID formats, secrets) this hook exits with code 2:
Claude Code then shows Claude the message below, instructing it not to repeat the values.
Only counts per type are reported - the values themselves are never printed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.guardrails.middleware import PIIRedactor  # noqa: E402


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        sys.exit(0)
    response = event.get("tool_response")
    if response is None:
        sys.exit(0)
    _, counts = PIIRedactor().redact(json.dumps(response) if not isinstance(response, str) else response)
    if counts:
        summary = ", ".join(f"{k} x{v}" for k, v in sorted(counts.items()))
        print(
            f"RetiQ PII guard: the tool result contained personal data ({summary}). "
            "Do not repeat, store or log these values; refer to them as [REDACTED].",
            file=sys.stderr,
        )
        sys.exit(2)
    sys.exit(0)


if __name__ == "__main__":
    main()

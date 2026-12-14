"""Claude Code PreToolUse hook - refund-cap guard (spec: "PreToolUse runs OPA refund-cap check").

Blocks (exit code 2, reason on stderr) when a tool call would:
1. (order/refund MCP tools) grant a refund / credit / discount / coupon above $50 without
   ``supervisor_hitl = True``;
2. write to the orders database directly (sqlite UPDATE/INSERT/DELETE on retail_orders.db)
   - refunds must go through the API so Cedar + HITL apply;
3. weaken the $50 cap rule in ``policies/refund.cedar`` (a human must make that change).

Reads the hook JSON from stdin. Never prints tool input back (it may contain user data).
"""

from __future__ import annotations

import json
import re
import sys

CAP = 50.0
_MONEY_CONTEXT = re.compile(
    r"(?:refund|credit|discount|coupon|voucher|compensat\w*|store[_ ]credit)\D{0,40}?\$?\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?",
    re.I,
)
_HITL = re.compile(r"supervisor_hitl\W{0,5}(?:=|:)\s*(?:true|True|1)")
_DB_WRITE = re.compile(r"retail_orders\.db.*\b(?:update|insert|delete|drop|replace)\b|\b(?:update|insert\s+into|delete\s+from|drop\s+table)\b.*\b(?:refund_requests|orders)\b", re.I | re.S)
_CAP_RULE = re.compile(r"context\.amount_cents\s*>\s*5000")


def block(reason: str) -> None:
    print(f"Blocked by RetiQ refund-cap hook: {reason}", file=sys.stderr)
    sys.exit(2)


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        block("could not parse hook input (fail closed)")
        return
    tool = str(event.get("tool_name", ""))
    tool_input = event.get("tool_input") or {}
    text = json.dumps(tool_input)

    if tool in {"Edit", "Write", "MultiEdit"}:
        path = str(tool_input.get("file_path", "")).replace("\\", "/")
        if path.endswith("policies/refund.cedar"):
            new = str(tool_input.get("content", "")) + str(tool_input.get("new_string", "")) + json.dumps(tool_input.get("edits", []))
            old = str(tool_input.get("old_string", ""))
            if (tool == "Write" and not _CAP_RULE.search(new)) or (_CAP_RULE.search(old) and not _CAP_RULE.search(new)):
                block("changes to the $50 auto-refund cap rule need a human reviewer - edit policies/refund.cedar manually")
        sys.exit(0)

    if tool == "Bash":
        if _DB_WRITE.search(str(tool_input.get("command", ""))):
            block("direct writes to the orders/refunds database are not allowed - use the API so Cedar policy and HITL apply")
        sys.exit(0)

    # Amount check applies to the order/refund tools (not to code or test files being edited).
    if _HITL.search(text):
        sys.exit(0)
    for whole, cents in _MONEY_CONTEXT.findall(text):
        amount = float(whole.replace(",", "") + (f".{cents}" if cents else ""))
        if amount > CAP:
            block(f"refund/credit/discount above ${CAP:.0f} requires supervisor_hitl = True")
    sys.exit(0)


if __name__ == "__main__":
    main()

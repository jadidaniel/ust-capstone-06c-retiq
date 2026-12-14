"""Claude Code PreToolUse hook - refund-cap guard (spec: "PreToolUse runs OPA refund-cap check").

Blocks (exit code 2, reason on stderr) when a tool call would:
1. (order/refund MCP tools) grant a refund / credit / discount / coupon above $50 without
   ``supervisor_hitl = True``;
2. write to the orders database directly (sqlite UPDATE/INSERT/DELETE on retail_orders.db)
   - refunds must go through the API so Cedar + HITL apply;
3. weaken the $50 cap. For Edit / Write / MultiEdit the hook works out the file as it would be
   *after* the change and checks that:
   * ``policies/refund.cedar`` still has the ``over_auto_refund_cap`` forbid rule with
     ``context.amount_cents > 5000`` (not commented out, not turned into a permit, no ``unless``);
   * ``app/guardrails/policy.py`` keeps ``HARD_AUTO_REFUND_CAP = 50.00`` and its check;
   * the project ``.claude/settings.json`` still runs this hook on Bash, PowerShell, Edit, Write,
     MultiEdit and the order MCP tools, and no settings file sets ``disableAllHooks``;
   * this hook script itself is not edited at all.
   Shell commands (Bash / PowerShell) that would change or delete those files are blocked too.

A human changes these files outside Claude Code (the "human reviewer" rule in CLAUDE.md).
This is a guard rail for the coding agent, not a sandbox: the runtime safety net in
``app/guardrails/policy.py`` and code review still apply.

Reads the hook JSON from stdin. Never prints tool input back (it may contain user data).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

CAP = 50.0
PROJECT_ROOT = Path(__file__).resolve().parents[2]

_MONEY_CONTEXT = re.compile(
    r"(?:refund|credit|discount|coupon|voucher|compensat\w*|store[_ ]credit)\D{0,40}?\$?\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?",
    re.I,
)
_HITL = re.compile(r"supervisor_hitl\W{0,5}(?:=|:)\s*(?:true|True|1)")
_DB_WRITE = re.compile(r"retail_orders\.db.*\b(?:update|insert|delete|drop|replace)\b|\b(?:update|insert\s+into|delete\s+from|drop\s+table)\b.*\b(?:refund_requests|orders)\b", re.I | re.S)

# --- protected content --------------------------------------------------------------------- #
_CAP_TEXT = re.compile(r"context\.amount_cents\s*>\s*5000(?!\d)")  # also used on edit fragments
_CEDAR_CAP_RULE = re.compile(
    r'@id\(\s*"over_auto_refund_cap"\s*\)\s*'
    r'forbid\s*\(\s*principal\s*,\s*action\s*==\s*Action::"auto_refund"\s*,\s*resource\s*\)\s*'
    r"when\s*\{\s*context\.amount_cents\s*>\s*5000\s*\}\s*;"
)
_PY_CAP_CONST = re.compile(r"^HARD_AUTO_REFUND_CAP\s*=\s*50(?:\.0+)?\s*(?:#.*)?$", re.M)
_PY_CAP_CHECK = re.compile(r"^\s*if amount > HARD_AUTO_REFUND_CAP:", re.M)
_HOOK_TOOLS = ("Bash", "PowerShell", "Edit", "Write", "MultiEdit", "mcp__retail_orders__issue_refund")

# --- shell commands that change files ------------------------------------------------------ #
_PROTECTED_NAMES = (
    r"refund\.cedar(?!schema)",
    r"guardrails[\\/]+policy\.py",
    r"pre_tool_refund_cap\.py",
    r"\.claude[\\/]+settings(?:\.local)?\.json",
)
_PROTECTED_DIRS = r"(?<![\w.-])(?<!data/)(?<!data\\)(?:\./)?(?:policies|scripts[\\/]+hooks|\.claude|app[\\/]+guardrails)[\\/]?(?![\w.\\/-])"
_SHELL_WRITE = re.compile(
    r"\b(?:rm|rmdir|mv|cp|dd|truncate|tee|ln|unlink|chmod|patch|del|erase|ren|rename|move|copy|xcopy|robocopy"
    r"|remove-item|move-item|copy-item|rename-item|set-content|add-content|out-file|clear-content|new-item)\b"
    r"|\bsed\b[^|;&\n]*\s-[a-z]*i|\bperl\b[^|;&\n]*\s-[a-z]*i"
    r"|\bgit\s+(?:checkout|restore|rm|mv|apply|reset|stash|clean|am|cherry-pick|revert)\b"
    r"|open\([^)]*['\"][wax+]|write_text|write_bytes|\.unlink\(|os\.remove|os\.rename|os\.replace|shutil\."
    r"|WriteAll(?:Text|Lines|Bytes)|AppendAll(?:Text|Lines)|\[System\.IO\.File\]::",
    re.I,
)
_SHELL_DESTRUCTIVE = re.compile(
    r"\b(?:rm|rmdir|mv|del|erase|rd|ren|rename|move|remove-item|move-item|rename-item)\b"
    r"|\bgit\s+(?:checkout|restore|rm|mv|reset|stash|clean)\b|shutil\.(?:rmtree|move)",
    re.I,
)


def block(reason: str) -> None:
    print(f"Blocked by RetiQ refund-cap hook: {reason}", file=sys.stderr)
    sys.exit(2)


def _norm(path: str) -> str:
    return path.replace("\\", "/").lower()


def _strip_cedar_comments(text: str) -> str:
    return re.sub(r"//[^\n]*", "", text)


def _after_edit(tool: str, tool_input: dict) -> str | None:
    """The file content as it would be after this Edit / Write / MultiEdit (None if unknown)."""
    if tool == "Write":
        return str(tool_input.get("content", ""))
    try:
        text = Path(str(tool_input.get("file_path", ""))).read_text(encoding="utf-8")
    except OSError:
        return None
    edits = tool_input.get("edits") if tool == "MultiEdit" else [tool_input]
    for e in edits or []:
        old, new = str(e.get("old_string", "")), str(e.get("new_string", ""))
        if old and old in text:  # an old_string that is not found makes the tool fail: no change
            text = text.replace(old, new) if e.get("replace_all") else text.replace(old, new, 1)
    return text


def _fragments(tool_input: dict) -> tuple[str, str]:
    edits = tool_input.get("edits") or [tool_input]
    return ("".join(str(e.get("old_string", "")) for e in edits),
            "".join(str(e.get("new_string", "")) + str(e.get("content", "")) for e in edits))


def _matcher_covers(matcher: str, tool: str) -> bool:
    if matcher in ("", "*"):  # Claude Code: empty or "*" matches every tool
        return True
    try:
        return re.fullmatch(matcher, tool) is not None
    except re.error:
        return False


def _check_settings(text: str, project_settings: bool) -> None:
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        block("this change leaves a Claude Code settings file unreadable (fail closed)")
        return
    if not isinstance(data, dict):
        block("Claude Code settings must be a JSON object (fail closed)")
    if data.get("disableAllHooks"):
        block("disabling Claude Code hooks needs a human reviewer")
    if not project_settings:
        return
    entries = (data.get("hooks") or {}).get("PreToolUse") or []
    for entry in entries:
        cmds = " ".join(str(h.get("command", "")) for h in entry.get("hooks", []) if isinstance(h, dict))
        if "pre_tool_refund_cap.py" in cmds and all(_matcher_covers(str(entry.get("matcher", "")), t) for t in _HOOK_TOOLS):
            return
    block("the refund-cap PreToolUse hook must stay wired to " + ", ".join(_HOOK_TOOLS) + " - a human must change that")


def check_file_edit(tool: str, tool_input: dict) -> None:
    raw_path = str(tool_input.get("file_path", ""))
    path = _norm(raw_path)

    if path.endswith("hooks/pre_tool_refund_cap.py"):
        block("the refund-cap hook itself needs a human reviewer - edit it manually")

    if path.endswith("policies/refund.cedar"):
        after = _after_edit(tool, tool_input)
        if after is None:  # file not readable here: fall back to the edit fragments
            old, new = _fragments(tool_input)
            if _CAP_TEXT.search(old) and not _CAP_TEXT.search(new):
                block("changes to the $50 auto-refund cap rule need a human reviewer - edit policies/refund.cedar manually")
            return
        if not _CEDAR_CAP_RULE.search(_strip_cedar_comments(after)):
            block("changes to the $50 auto-refund cap rule need a human reviewer - edit policies/refund.cedar manually")
        return

    if path.endswith("guardrails/policy.py"):
        after = _after_edit(tool, tool_input)
        if after is None:
            old, new = _fragments(tool_input)
            if _PY_CAP_CONST.search(old) and not _PY_CAP_CONST.search(new):
                block("the $50 HARD_AUTO_REFUND_CAP safety net needs a human reviewer")
            return
        if not (_PY_CAP_CONST.search(after) and _PY_CAP_CHECK.search(after)):
            block("the $50 HARD_AUTO_REFUND_CAP safety net needs a human reviewer")
        return

    if re.search(r"(?:^|/)\.claude/settings(?:\.local)?\.json$", path):
        after = _after_edit(tool, tool_input)
        if after is None:
            after = str(tool_input.get("content", "")) if tool == "Write" else "{}"
        try:
            project = Path(raw_path).resolve() == (PROJECT_ROOT / ".claude" / "settings.json").resolve()
        except OSError:
            project = False
        _check_settings(after, project)


def check_shell(command: str) -> None:
    if _DB_WRITE.search(command):
        block("direct writes to the orders/refunds database are not allowed - use the API so Cedar policy and HITL apply")
    if re.search(r"disableAllHooks", command, re.I):
        block("disabling Claude Code hooks needs a human reviewer")
    for name in _PROTECTED_NAMES:
        target = re.compile(name, re.I)
        if target.search(command) and (
            _SHELL_WRITE.search(command) or re.search(r">{1,2}\s*[\"']?[^\s\"'|;&>]*" + name, command, re.I)
        ):
            block("shell changes to the refund cap, its safety net or this hook need a human reviewer")
    if re.search(_PROTECTED_DIRS, command, re.I) and _SHELL_DESTRUCTIVE.search(command):
        block("moving or deleting the policy, hook or guardrail folders needs a human reviewer")


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        block("could not parse hook input (fail closed)")
        return
    if not isinstance(event, dict):
        block("unexpected hook input (fail closed)")
    tool = str(event.get("tool_name", ""))
    tool_input = event.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        block("unexpected tool input (fail closed)")

    if tool in {"Edit", "Write", "MultiEdit"}:
        check_file_edit(tool, tool_input)
        sys.exit(0)

    if tool in {"Bash", "PowerShell"}:
        check_shell(str(tool_input.get("command", "")))
        sys.exit(0)

    # Amount check applies to the order/refund tools (not to code or test files being edited).
    text = json.dumps(tool_input)
    if _HITL.search(text):
        sys.exit(0)
    for whole, cents in _MONEY_CONTEXT.findall(text):
        amount = float(whole.replace(",", "") + (f".{cents}" if cents else ""))
        if amount > CAP:
            block(f"refund/credit/discount above ${CAP:.0f} requires supervisor_hitl = True")
    sys.exit(0)


if __name__ == "__main__":
    main()

"""Claude Code hook scripts (.claude/settings.json) run as subprocesses with sample events."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests import placeholders as ph

ROOT = Path(__file__).resolve().parent.parent
PRE = ROOT / "scripts" / "hooks" / "pre_tool_refund_cap.py"
POST = ROOT / "scripts" / "hooks" / "post_tool_pii_scan.py"
DB_WRITE = "sqlite3 data/retail_orders.db " + '"' + "UP" + "DATE refund_requests SET status='approved'" + '"'
CAP_LINE = "when { context.amount_cents > " + "5000 };"
PY_CAP = "HARD_AUTO_REFUND_CAP = " + "50.00"


def run(script: Path, event) -> subprocess.CompletedProcess:
    data = event if isinstance(event, str) else json.dumps(event)
    return subprocess.run([sys.executable, str(script)], input=data, capture_output=True, text=True, timeout=30)


def edit(path, old, new, **extra):
    return {"tool_name": "Edit", "tool_input": {"file_path": str(path), "old_string": old, "new_string": new, **extra}}


def shell(command, tool="Bash"):
    return {"tool_name": tool, "tool_input": {"command": command}}


def assert_hook(event, code):
    result = run(PRE, event)
    assert result.returncode == code, result.stderr
    if code == 2:
        assert "RetiQ refund-cap hook" in result.stderr


@pytest.fixture()
def repo_copy(tmp_path):
    """Copies of the protected files, so the hook can work out the file after an edit."""
    for rel in ("policies/refund.cedar", "app/guardrails/policy.py", ".claude/settings.json"):
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, dst)
    return tmp_path


@pytest.mark.parametrize("event,code", [
    ({"tool_name": "mcp__retail_orders__issue_refund", "tool_input": {"order_id": "ORD-1003", "refund_amount": 120}}, 2),
    ({"tool_name": "mcp__retail_orders__issue_refund", "tool_input": {"refund_amount": "$1,250.00"}}, 2),
    ({"tool_name": "mcp__retail_orders__issue_refund", "tool_input": {"refund_amount": 120, "supervisor_hitl": True}}, 0),
    ({"tool_name": "mcp__retail_orders__issue_refund", "tool_input": {"refund_amount": 24.5}}, 0),
    ({"tool_name": "mcp__retail_orders__lookup_order", "tool_input": {"order_id": "ORD-1001", "user_id": "CUST-001"}}, 0),
    (shell(DB_WRITE), 2),
    (shell(DB_WRITE, "PowerShell"), 2),
    (shell("python -m pytest -q"), 0),
    ({"tool_name": "Write", "tool_input": {"file_path": "tests/x.py", "content": "refund me $10,000"}}, 0),
    # file not readable at this path: falls back to the edit fragments
    (edit("C:/r/policies/refund.cedar", CAP_LINE, CAP_LINE.replace("5000", "9000")), 2),
    (edit("C:/r/policies/refund.cedar", CAP_LINE, CAP_LINE.replace("5000", "50000")), 2),
    (edit("C:/r/policies/refund.cedar", "// comment", "// better comment"), 0),
    ("not json", 2),
    ("[1, 2]", 2),
])
def test_pre_tool_refund_cap_hook(event, code):
    assert_hook(event, code)


# ------------------------------------------------------------ refund.cedar, file as it would be after the edit
@pytest.mark.parametrize("old,new,code", [
    (CAP_LINE, CAP_LINE.replace("5000", "50000"), 2),                     # raise the cap (was let through)
    (CAP_LINE, CAP_LINE.replace("5000", "4000"), 2),                      # any change to the cap needs a human
    (CAP_LINE, "// " + CAP_LINE, 2),                                       # comment it out
    (CAP_LINE, CAP_LINE.replace("};", "} unless { principal.role == \"customer\" };"), 2),
    ('@id("over_auto_refund_cap")\nforbid', '@id("over_auto_refund_cap")\npermit', 2),  # forbid -> permit
    ('@id("over_auto_refund_cap")', '@id("cap_v2")', 2),                   # rename the rule
    ("// $50 auto-refund cap (amounts", "// $50 auto-refund limit (amounts", 0),  # comment only
    ('@id("not_delivered")', '@id("order_not_delivered")', 0),             # another rule
])
def test_refund_cedar_cap_rule_is_protected(repo_copy, old, new, code):
    assert_hook(edit(repo_copy / "policies" / "refund.cedar", old, new), code)


def test_refund_cedar_write_and_multiedit(repo_copy):
    path = repo_copy / "policies" / "refund.cedar"
    current = path.read_text(encoding="utf-8")
    assert_hook({"tool_name": "Write", "tool_input": {"file_path": str(path), "content": current + "\n// note\n"}}, 0)
    assert_hook({"tool_name": "Write", "tool_input": {"file_path": str(path), "content": current.replace("5000", "50000")}}, 2)
    multi = {"tool_name": "MultiEdit", "tool_input": {"file_path": str(path), "edits": [
        {"old_string": "// RetiQ refund", "new_string": "// RetiQ refund (v2)"},
        {"old_string": CAP_LINE, "new_string": CAP_LINE.replace("5000", "7500")},
    ]}}
    assert_hook(multi, 2)


# ------------------------------------------------------------ Python safety net
@pytest.mark.parametrize("old,new,code", [
    (PY_CAP, PY_CAP.replace("50.00", "500.00"), 2),
    (PY_CAP, "# " + PY_CAP, 2),
    ("            if amount > HARD_AUTO_REFUND_CAP:", "            if False:", 2),
    ('logger = logging.getLogger(__name__)', 'logger = logging.getLogger("retiq.policy")', 0),
])
def test_python_safety_net_is_protected(repo_copy, old, new, code):
    assert_hook(edit(repo_copy / "app" / "guardrails" / "policy.py", old, new), code)


# ------------------------------------------------------------ the hook and its wiring
def test_hook_script_cannot_be_edited():
    assert_hook(edit(PRE, "CAP = 50.0", "CAP = 5000.0"), 2)
    assert_hook({"tool_name": "Write", "tool_input": {"file_path": str(PRE), "content": "import sys; sys.exit(0)"}}, 2)


def test_project_settings_must_keep_the_hook():
    settings = ROOT / ".claude" / "settings.json"
    text = settings.read_text(encoding="utf-8")
    matcher = json.loads(text)["hooks"]["PreToolUse"][0]["matcher"]
    assert_hook({"tool_name": "Write", "tool_input": {"file_path": str(settings), "content": "{}"}}, 2)
    assert_hook(edit(settings, matcher, matcher.replace("Bash|", "")), 2)
    assert_hook(edit(settings, matcher, matcher.replace("PowerShell|", "")), 2)
    assert_hook(edit(settings, "pre_tool_refund_cap.py", "noop.py"), 2)
    assert_hook(edit(settings, '"timeout": 15', '"timeout": 20', replace_all=True), 0)
    assert_hook({"tool_name": "Write", "tool_input": {"file_path": str(settings), "content": "{not json"}}, 2)


def test_no_settings_file_may_disable_hooks(repo_copy):
    local = repo_copy / ".claude" / "settings.local.json"
    assert_hook({"tool_name": "Write", "tool_input": {"file_path": str(local), "content": '{"disableAllHooks": true}'}}, 2)
    assert_hook({"tool_name": "Write", "tool_input": {"file_path": str(local), "content": '{"permissions": {}}'}}, 0)
    # a copy of settings.json outside this project is not the live config: only disableAllHooks matters
    assert_hook(edit(repo_copy / ".claude" / "settings.json", "pre_tool_refund_cap.py", "noop.py"), 0)


# ------------------------------------------------------------ shell commands
@pytest.mark.parametrize("command,code", [
    ("sed -i 's/5000/50000/' policies/refund.cedar", 2),
    ("rm policies/refund.cedar", 2),
    ("mv policies/refund.cedar /tmp/x", 2),
    ("echo 'permit (principal, action, resource);' >> policies/refund.cedar", 2),
    ("git checkout HEAD~3 -- policies/refund.cedar", 2),
    ("python -c \"open('app/guardrails/policy.py','w').write('')\"", 2),
    ("Set-Content -Path policies\\refund.cedar -Value ''", 2),
    ("Remove-Item -Recurse policies", 2),
    ("rm -rf scripts/hooks", 2),
    ("rm -r \"C:/work/retiq/policies\"", 2),
    ("cp /tmp/hook.py scripts/hooks/pre_tool_refund_cap.py", 2),
    ("echo '{\"disableAllHooks\": true}' > .claude/settings.local.json", 2),
    ("cat policies/refund.cedar", 0),
    ("grep -n 5000 policies/refund.cedar app/guardrails/policy.py", 0),
    ("git diff -- policies/refund.cedar 2>&1 | head", 0),
    ("git add policies/refund.cedar && git status --short", 0),
    ("ls policies data/policies", 0),
    ("rm -rf data/policies/tmp_copy", 0),
    ("rm -rf data/chroma", 0),
    ("python -m pytest tests/test_policy_cedar.py -q", 0),
])
def test_shell_changes_to_protected_files(command, code):
    assert_hook(shell(command), code)
    assert_hook(shell(command, "PowerShell"), code)


# ------------------------------------------------------------ PostToolUse + wiring
def test_post_tool_pii_hook_reports_counts_only():
    result = run(POST, {"tool_name": "mcp__retail_orders__lookup_order", "tool_response": {"email": ph.EMAIL}})
    assert result.returncode == 2 and "EMAIL x1" in result.stderr and ph.EMAIL not in result.stderr
    clean = run(POST, {"tool_name": "mcp__retail_orders__lookup_order", "tool_response": {"status": "Shipped"}})
    assert clean.returncode == 0


def test_settings_json_wires_both_hooks():
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
    pre = settings["hooks"]["PreToolUse"][0]
    post = settings["hooks"]["PostToolUse"][0]
    assert "pre_tool_refund_cap.py" in pre["hooks"][0]["command"]
    for tool in ("Bash", "PowerShell", "Edit", "Write", "MultiEdit", "mcp__retail_orders__lookup_order"):
        assert __import__("re").fullmatch(pre["matcher"], tool), tool
    assert "post_tool_pii_scan.py" in post["hooks"][0]["command"]

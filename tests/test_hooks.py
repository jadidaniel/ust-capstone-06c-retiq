"""Claude Code hook scripts (.claude/settings.json) run as subprocesses with sample events."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests import placeholders as ph

ROOT = Path(__file__).resolve().parent.parent
PRE = ROOT / "scripts" / "hooks" / "pre_tool_refund_cap.py"
POST = ROOT / "scripts" / "hooks" / "post_tool_pii_scan.py"
DB_WRITE = "sqlite3 data/retail_orders.db " + '"' + "UP" + "DATE refund_requests SET status='approved'" + '"'


def run(script: Path, event) -> subprocess.CompletedProcess:
    data = event if isinstance(event, str) else json.dumps(event)
    return subprocess.run([sys.executable, str(script)], input=data, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("event,code", [
    ({"tool_name": "mcp__retail_orders__issue_refund", "tool_input": {"order_id": "ORD-1003", "refund_amount": 120}}, 2),
    ({"tool_name": "mcp__retail_orders__issue_refund", "tool_input": {"refund_amount": "$1,250.00"}}, 2),
    ({"tool_name": "mcp__retail_orders__issue_refund", "tool_input": {"refund_amount": 120, "supervisor_hitl": True}}, 0),
    ({"tool_name": "mcp__retail_orders__issue_refund", "tool_input": {"refund_amount": 24.5}}, 0),
    ({"tool_name": "mcp__retail_orders__lookup_order", "tool_input": {"order_id": "ORD-1001", "user_id": "CUST-001"}}, 0),
    ({"tool_name": "Bash", "tool_input": {"command": DB_WRITE}}, 2),
    ({"tool_name": "Bash", "tool_input": {"command": "python -m pytest -q"}}, 0),
    ({"tool_name": "Write", "tool_input": {"file_path": "tests/x.py", "content": "refund me $10,000"}}, 0),
    ({"tool_name": "Edit", "tool_input": {"file_path": "C:/r/policies/refund.cedar",
                                          "old_string": "when { context.amount_cents > 5000 };",
                                          "new_string": "when { context.amount_cents > 9000 };"}}, 2),
    ({"tool_name": "Edit", "tool_input": {"file_path": "C:/r/policies/refund.cedar",
                                          "old_string": "// comment", "new_string": "// better comment"}}, 0),
    ("not json", 2),
])
def test_pre_tool_refund_cap_hook(event, code):
    result = run(PRE, event)
    assert result.returncode == code, result.stderr
    if code == 2:
        assert "RetiQ refund-cap hook" in result.stderr


def test_post_tool_pii_hook_reports_counts_only():
    result = run(POST, {"tool_name": "mcp__retail_orders__lookup_order", "tool_response": {"email": ph.EMAIL}})
    assert result.returncode == 2 and "EMAIL x1" in result.stderr and ph.EMAIL not in result.stderr
    clean = run(POST, {"tool_name": "mcp__retail_orders__lookup_order", "tool_response": {"status": "Shipped"}})
    assert clean.returncode == 0


def test_settings_json_wires_both_hooks():
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
    pre = settings["hooks"]["PreToolUse"][0]
    post = settings["hooks"]["PostToolUse"][0]
    assert "pre_tool_refund_cap.py" in pre["hooks"][0]["command"] and "mcp__retail_orders__" in pre["matcher"]
    assert "post_tool_pii_scan.py" in post["hooks"][0]["command"]

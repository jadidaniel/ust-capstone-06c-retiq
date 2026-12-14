"""The audit log survives a restart: recent events are reloaded and the hash chain continues."""

from __future__ import annotations

import json

from app.guardrails.audit import AuditLog


def _fill(log: AuditLog, n: int, decision: str = "allow") -> None:
    for i in range(n):
        log.record(request_id=f"req{i}", user_id="CUST-001", layer="L2", decision=decision, reason="x")


def test_restart_reloads_events_and_continues_the_chain(tmp_path):
    first = AuditLog(tmp_path)
    _fill(first, 3)
    _fill(first, 1, decision="block")
    second = AuditLog(tmp_path)  # simulated restart
    assert second.resumed and second.integrity_ok
    assert len(second.recent(100)) == 4 and sum(e["decision"] == "block" for e in second.recent(100)) == 1
    second.record(request_id="after", user_id="CUST-001", layer="L2", decision="allow")
    assert second.verify_chain()
    assert AuditLog(tmp_path).verify_chain()  # and again after a second restart


def test_only_the_newest_events_are_kept_in_memory(tmp_path):
    log = AuditLog(tmp_path)
    _fill(log, 30)
    assert len(AuditLog(tmp_path, keep=10).recent(100)) == 10


def test_older_chain_segments_are_shown_but_the_latest_is_continued(tmp_path):
    a = AuditLog(tmp_path)
    _fill(a, 2)
    b = AuditLog(tmp_path)  # resumes a's chain...
    b._prev, b._chain = "0" * 64, []  # ...then force a restart-style new genesis, as older versions wrote
    _fill(b, 2)
    c = AuditLog(tmp_path)
    assert c.resumed and c.integrity_ok and len(c.recent(100)) == 4
    c.record(request_id="n", user_id="CUST-001", layer="L2", decision="allow")
    assert c.verify_chain()


def test_tampered_file_starts_a_new_chain_and_flags_it(tmp_path):
    log = AuditLog(tmp_path)
    _fill(log, 3)
    path = tmp_path / "audit.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[1])
    rec["decision"] = "allow-edited"
    lines[1] = json.dumps(rec, sort_keys=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    reloaded = AuditLog(tmp_path)
    assert not reloaded.integrity_ok and not reloaded.resumed
    reloaded.record(request_id="new", user_id="CUST-001", layer="L2", decision="allow")
    assert reloaded.verify_chain()  # the new chain itself is valid


def test_empty_or_missing_log_dir_is_fine(tmp_path):
    assert AuditLog(tmp_path / "none").recent(10) == []
    assert AuditLog(None).recent(10) == []

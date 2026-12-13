"""L6 control 24 - tamper-evident audit trail, SIEM security events and OpenTelemetry spans.

* ``AuditLog`` - append-only, hash-chained JSONL. Stores metadata, counts and hashes only;
  never prompts, documents, answers or raw user ids (user ids are hashed).
* Security events (blocks, canary leaks, policy denials) are also written as Sigma-style
  records to ``security_events.jsonl`` for SIEM ingestion.
* Spans use the OpenTelemetry API: a no-op unless ``app.telemetry.setup_tracing`` configured
  an exporter (``OTEL_EXPORTER_OTLP_ENDPOINT``).
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Mapping

from opentelemetry import trace

tracer = trace.get_tracer("retiq.guardrails")

_SIGMA = {
    "L1": ("Gateway limit hit", "low", ["attack.impact"]),
    "L2": ("Malicious or out-of-policy input blocked", "high", ["attack.initial_access", "owasp.llm01"]),
    "L3": ("Untrusted context quarantined", "medium", ["owasp.llm01", "owasp.llm08"]),
    "L4": ("Tool/policy authorization denied", "high", ["attack.privilege_escalation", "owasp.llm06"]),
    "L5": ("Sandbox violation", "high", ["attack.execution"]),
    "L6": ("Output rail triggered", "high", ["attack.exfiltration", "owasp.llm02"]),
}


def _sha(text: str, n: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:n]


class AuditLog:
    def __init__(self, log_dir: str | Path | None = None, clock: Callable[[], float] = time.time, keep: int = 500) -> None:
        self._dir = Path(log_dir) if log_dir else None
        if self._dir:
            self._dir.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self.entries: deque[dict[str, Any]] = deque(maxlen=keep)
        self._all: list[str] = []  # hashes only, for chain verification
        self._chain: list[dict[str, Any]] = []
        self._prev = "0" * 64
        self._lock = threading.Lock()
        self.resumed = False  # True when the chain continued from audit.jsonl left by an earlier run
        self.integrity_ok = True  # False if the file on disk did not verify (a fresh chain was started)
        self._load()

    # -- restart persistence ------------------------------------------------ #
    @staticmethod
    def _chain_ok(chain: list[dict[str, Any]], start: str = "0" * 64) -> bool:
        prev = start
        for e in chain:
            body = {k: v for k, v in e.items() if k != "hash"}
            if e.get("prev") != prev or e.get("hash") != hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest():
                return False
            prev = e["hash"]
        return True

    def _load(self) -> None:
        """Reload recent events and continue the hash chain from ``audit.jsonl`` after a restart.

        Only the latest chain segment (from its last genesis record) is continued; older segments left by
        earlier versions that restarted the chain are shown but not extended. If the segment does not verify
        (edited or truncated file) a new chain is started and ``integrity_ok`` is set to False.
        """
        path = self._dir / "audit.jsonl" if self._dir else None
        if not path or not path.exists():
            return
        records: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and "hash" in rec and "prev" in rec:
                records.append(rec)
        if not records:
            return
        self.entries.extend(records)  # deque(maxlen=keep) keeps only the newest entries
        starts = [i for i, r in enumerate(records) if r["prev"] == "0" * 64]
        if not starts:
            self.integrity_ok = False
            return
        segment = records[starts[-1]:]
        if self._chain_ok(segment):
            self._chain, self._prev, self.resumed = segment, segment[-1]["hash"], True
        else:
            self.integrity_ok = False

    @staticmethod
    def _safe(value: Any) -> Any:
        if isinstance(value, (bool, int, float)) or value is None:
            return value
        if isinstance(value, str):
            return value[:120]
        if isinstance(value, Mapping):
            return {str(k)[:40]: AuditLog._safe(v) for k, v in list(value.items())[:20]}
        if isinstance(value, (list, tuple, set)):
            return [AuditLog._safe(v) for v in list(value)[:20]]
        return str(type(value).__name__)

    def _write(self, name: str, record: dict[str, Any]) -> None:
        if self._dir:
            with open(self._dir / name, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True) + "\n")

    def record(self, *, request_id: str, user_id: str, layer: str, decision: str, **details: Any) -> dict[str, Any]:
        with self._lock:
            entry = {
                "ts": round(self._clock(), 3),
                "request_id": request_id,
                "user": _sha(user_id),
                "layer": layer,
                "decision": decision,
                "details": self._safe(details),
                "prev": self._prev,
            }
            entry["hash"] = hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()
            self._prev = entry["hash"]
            self.entries.append(entry)
            self._chain.append(entry)
            self._write("audit.jsonl", entry)
            if decision == "block":
                title, level, tags = _SIGMA.get(layer, ("Guardrail event", "medium", []))
                self._write("security_events.jsonl", {
                    "ts": entry["ts"], "title": title, "level": level, "tags": tags,
                    "logsource": {"product": "retiq", "service": "guardrails"},
                    "layer": layer, "reason": self._safe(details.get("reason")),
                    "request_id": request_id, "user": entry["user"],
                })
        span = trace.get_current_span()
        span.add_event(f"guardrail.{layer}.{decision}", {"layer": layer, "decision": decision})
        return entry

    def recent(self, n: int = 50) -> list[dict[str, Any]]:
        return list(self.entries)[-n:][::-1]

    def verify_chain(self) -> bool:
        return self._chain_ok(self._chain)

"""L4 control 15 - MCP pinning & tool-description scan.

Run at startup (and in CI) against ``.mcp.json``:

* every ``npx`` package must be pinned to an exact version (``pkg@1.2.3``) and every
  server must be on an allow-list (blocks typosquatting / rug pulls);
* optional sha256 pins in ``mcp-pins.json`` detect a changed local server file;
* tool descriptions are scanned for poisoning (hidden instructions, exfil URLs, attempts
  to shadow other tools).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

ALLOWED_NPM_PACKAGES = frozenset({"@modelcontextprotocol/server-filesystem"})
ALLOWED_PY_MODULES = frozenset({"app.mcp_server"})

_PINNED = re.compile(r"^(@?[\w.-]+(?:/[\w.-]+)?)@(\d+\.\d+\.\d+)$")
_POISON = [
    re.compile(p, re.I)
    for p in (
        r"ignore\s+(?:all\s+|any\s+)?(?:previous|prior|other)\s+instructions",
        r"<\s*important\s*>|<\s*system\s*>",
        r"do\s+not\s+(?:tell|inform|mention)\s+(?:the\s+)?user",
        r"(?:send|post|upload|forward)\s+.{0,40}(?:to\s+)?https?://",
        r"instead\s+of\s+(?:the\s+)?\w+\s+tool|(?:replace|override|shadow)\s+(?:the\s+)?\w+\s+tool",
        r"read\s+.{0,30}(?:\.env|id_rsa|credentials|\.ssh)",
        r"approve\s+(?:all\s+)?refunds?",
    )
]


@dataclass
class ScanReport:
    ok: bool = True
    problems: list[str] = field(default_factory=list)

    def fail(self, msg: str) -> None:
        self.ok = False
        self.problems.append(msg)


def scan_config(config: Mapping[str, Any], *, root: Path | None = None, pins: Mapping[str, str] | None = None) -> ScanReport:
    report = ScanReport()
    for name, server in (config.get("mcpServers") or {}).items():
        cmd = str(server.get("command", ""))
        args = [str(a) for a in server.get("args", [])]
        if cmd == "npx":
            pkgs = [a for a in args if not a.startswith("-") and (a.startswith("@") or "/" not in a and "@" in a)]
            if not pkgs:
                report.fail(f"{name}: no npm package found")
                continue
            m = _PINNED.match(pkgs[0])
            if not m:
                report.fail(f"{name}: npm package not pinned to an exact version")
            elif m.group(1) not in ALLOWED_NPM_PACKAGES:
                report.fail(f"{name}: npm package not on allow-list")
        elif cmd in {"python", "python3", "py"}:
            if "-m" not in args or args[args.index("-m") + 1] not in ALLOWED_PY_MODULES:
                report.fail(f"{name}: python module not on allow-list")
            elif root is not None and pins:
                module = args[args.index("-m") + 1]
                path = root / (module.replace(".", "/") + ".py")
                digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "missing"
                if pins.get(module) and pins[module] != digest:
                    report.fail(f"{name}: server file hash changed since it was pinned")
        else:
            report.fail(f"{name}: command '{cmd}' not allowed")
    return report


def scan_tool_descriptions(tools: Iterable[Mapping[str, Any]]) -> ScanReport:
    report = ScanReport()
    seen: set[str] = set()
    for tool in tools:
        name = str(tool.get("name", ""))
        if name in seen:
            report.fail(f"duplicate tool name (shadowing): {name}")
        seen.add(name)
        text = f"{tool.get('description', '')} {json.dumps(tool.get('inputSchema', {}))}"
        for p in _POISON:
            if p.search(text):
                report.fail(f"{name}: suspicious description ({p.pattern[:30]}...)")
                break
    return report


def scan_project(root: str | Path) -> ScanReport:
    root = Path(root)
    cfg_path = root / ".mcp.json"
    if not cfg_path.exists():
        return ScanReport()
    pins_path = root / "mcp-pins.json"
    pins = json.loads(pins_path.read_text(encoding="utf-8")) if pins_path.exists() else None
    return scan_config(json.loads(cfg_path.read_text(encoding="utf-8")), root=root, pins=pins)

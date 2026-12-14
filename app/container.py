"""Builds the application object graph from settings (used by the API, MCP server and tests)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable

from app import llm_router
from app.agents.cx_resolution import CXResolutionAgent
from app.agents.graph import Orchestrator
from app.agents.intent_router import IntentRouterAgent
from app.config import ROOT, Settings, check_settings, get_settings
from app.db import RetailDB, open_db
from app.guardrails.audit import AuditLog
from app.guardrails.mcp_scan import ScanReport, scan_project
from app.guardrails.middleware import GatewayBudget, InputRails, OBOTokenService, OutputGuard, PIIRedactor, SandboxChecker
from app.guardrails.policy import CedarPolicyEngine
from app.rag import PolicyRetriever
from app.tools import TOOL_NAMES, RetailTools


@dataclass
class Container:
    settings: Settings
    db: RetailDB
    policy: CedarPolicyEngine
    retriever: PolicyRetriever
    audit: AuditLog
    orchestrator: Orchestrator
    mcp_report: ScanReport


def build(settings: Settings | None = None, *, llm: Callable[..., llm_router.LLMResponse] | None = None,
          gateway: GatewayBudget | None = None) -> Container:
    s = settings or get_settings()
    check_settings(s)  # fail closed on a bad GUARDRAILS_MODE / demo settings in production
    db = open_db(s.db_path, s.seed_path)
    obo = OBOTokenService(s.obo_signing_key)
    policy = CedarPolicyEngine(s.cedar_dir)
    sandbox = SandboxChecker(allowed_tools=TOOL_NAMES, workdir=str(ROOT / "data"))
    tools = RetailTools(db, obo, policy, sandbox)
    retriever = PolicyRetriever(s.policies_dir, s.chroma_dir, mode=s.rag_mode)
    redactor = PIIRedactor()
    audit = AuditLog(s.log_dir)
    chat = llm or llm_router.chat
    orchestrator = Orchestrator(
        db=db, tools=tools, obo=obo, retriever=retriever,
        input_rails=InputRails(gateway=gateway or GatewayBudget(), redactor=redactor),
        output_guard=OutputGuard(redactor, allowed_link_hosts=[h for h in os.getenv("ALLOWED_LINK_HOSTS", "").split(",") if h]),
        audit=audit, intent_agent=IntentRouterAgent(chat), cx_agent=CXResolutionAgent(chat),
    )
    return Container(s, db, policy, retriever, audit, orchestrator, scan_project(ROOT))

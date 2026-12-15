"""LangGraph orchestration: Customer chat -> L2 rails -> IntentRouter -> tools/InventoryAgent/
Cedar -> policy RAG (L3) -> CXResolutionAgent -> L6 output rails -> audit.

    START -> input_rails -> classify --(WISMO/RETURN/INVENTORY)--> gather -> retrieve -> draft -> output_rails -> END
                                     \\--(GREETING/OUT_OF_SCOPE)-----------------------> draft

Any ``GuardrailViolation`` stops the graph and is returned as a blocked response; any other
exception fails closed (blocked, ``internal_error``). Nothing raw is logged.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from opentelemetry import trace

from app.agents.conversation import ConversationBuffer
from app.agents.cx_resolution import CXResolutionAgent, template
from app.agents.intent_router import IntentRouterAgent, greeting_kind
from app.agents.inventory import InventoryAgent
from app.db import RetailDB
from app.guardrails.audit import AuditLog
from app.guardrails.middleware import (
    BLOCK_MESSAGE,
    GuardrailViolation,
    InputRails,
    MemoryGuard,
    OBOTokenService,
    OutputGuard,
    Spotlighter,
    role_has_scope,
    sha,
)
from app.rag import PolicyRetriever
from app.tools import RetailTools

tracer = trace.get_tracer("retiq.orchestrator")

AGENT_SCOPES = ("orders:read", "orders:read_any", "inventory:read", "refund:request")
RECENT_ORDERS = 5


class ChatState(TypedDict, total=False):
    request_id: str
    user_id: str
    role: str
    message: str
    redacted: str
    intent: str
    intent_source: str
    order_id: str | None
    order_ref: str | None
    history: list[dict[str, str]]
    return_reason: str
    status_only: bool
    obo_token: str
    facts: dict[str, Any]
    citations: list[str]
    sources: list[str]
    policy_context: str
    spotlight_instructions: str
    canary: str
    draft: str
    provider: str | None
    answer: str
    rail_actions: list[str]
    suggestions: list[str]


@dataclass
class ChatResult:
    request_id: str
    answer: str
    intent: str | None = None
    blocked: bool = False
    blocked_layer: str | None = None
    reason: str | None = None
    provider: str | None = None
    refund: dict[str, Any] | None = None
    citations: list[str] = field(default_factory=list)
    rail_actions: list[str] = field(default_factory=list)
    latency_ms: int = 0
    ai_generated: bool = True
    suggestions: list[str] = field(default_factory=list)  # quick replies, e.g. order ids to pick from


class Orchestrator:
    def __init__(
        self, *, db: RetailDB, tools: RetailTools, obo: OBOTokenService, retriever: PolicyRetriever,
        input_rails: InputRails, output_guard: OutputGuard, audit: AuditLog,
        intent_agent: IntentRouterAgent | None = None, cx_agent: CXResolutionAgent | None = None,
        conversation: ConversationBuffer | None = None,
    ) -> None:
        self.db, self.tools, self.obo, self.retriever = db, tools, obo, retriever
        self.input_rails, self.output, self.audit = input_rails, output_guard, audit
        self.intent_agent = intent_agent or IntentRouterAgent()
        self.cx_agent = cx_agent or CXResolutionAgent()
        self.conversation = conversation or ConversationBuffer()
        self.inventory_agent = InventoryAgent(tools, db)
        self.spotlighter = Spotlighter(input_rails.injection)
        self.memory_guard = MemoryGuard()
        self.graph = self._build()

    # ------------------------------------------------------------------ nodes
    def _input_rails(self, s: ChatState) -> ChatState:
        screened = self.input_rails.screen(s["user_id"], s["message"])
        self.audit.record(request_id=s["request_id"], user_id=s["user_id"], layer="L2", decision="allow",
                          pii=screened.pii_counts, est_tokens=screened.est_tokens)
        return {"redacted": screened.redacted}

    def _classify(self, s: ChatState) -> ChatState:
        last = self.db.memory_get(s["user_id"], "last_order_id")
        awaiting = self.db.memory_get(s["user_id"], "awaiting_order_for")
        history = self.conversation.history(s["user_id"])
        res = self.intent_agent.classify(s["redacted"], last_order_id=last, awaiting_order_for=awaiting, history=history)
        scopes = [sc for sc in AGENT_SCOPES if role_has_scope(s["role"], sc)]
        token = self.obo.issue(s["user_id"], s["role"], agent_id=f"agent:{res.intent.lower()}", scopes=scopes)
        self.audit.record(request_id=s["request_id"], user_id=s["user_id"], layer="L4", decision="allow",
                          event="obo_issued", intent=res.intent, source=res.source, scopes=scopes)
        return {"intent": res.intent, "intent_source": res.source, "order_id": res.order_id, "order_ref": res.order_ref,
                "history": history, "return_reason": res.reason, "obo_token": token,
                "status_only": res.status_only}

    def _route(self, s: ChatState) -> str:
        return "gather" if s["intent"] in {"WISMO", "RETURN", "INVENTORY"} else "draft"

    def _gather(self, s: ChatState) -> ChatState:
        token, intent, oid = s["obo_token"], s["intent"], s.get("order_id")
        facts: dict[str, Any] = {"intent": intent, "order_id": oid}
        if s.get("order_ref"):
            facts["order_ref"] = s["order_ref"]
        order = self.tools.lookup_order(token, oid) if oid else None
        facts["order"] = order.public_view() if order else None
        if intent in {"WISMO", "RETURN"} and order is None and role_has_scope(s["role"], "orders:read"):
            # no (valid) order number: offer the customer's own recent orders to pick from (OBO-scoped)
            mine = sorted(self.tools.list_my_orders(token), key=lambda o: o.order_date, reverse=True)
            if intent == "RETURN":
                mine = [o for o in mine if o.status == "Delivered"] or mine
            facts["recent_orders"] = [
                {"order_id": o.order_id, "item_name": o.item_name, "status": o.status} for o in mine[:RECENT_ORDERS]
            ]
        if order is not None:  # control 11: validated memory write
            self.memory_guard.validate("last_order_id", order.order_id)
            self.db.memory_put(s["user_id"], "last_order_id", order.order_id)
        if intent == "RETURN" and s.get("status_only"):
            # Read-only: report the customer's existing refund requests. Never creates one.
            facts["status_only"] = True
            mine = self.db.list_refunds(user_id=s["user_id"])
            if order is not None:
                mine = [r for r in mine if r["order_id"] == order.order_id]
            facts["refund_status"] = [
                {"request_id": r["request_id"], "order_id": r["order_id"], "amount": r["amount"],
                 "status": r["status"], "note": r.get("decision_note") or ""} for r in mine[:RECENT_ORDERS]
            ]
            self.audit.record(request_id=s["request_id"], user_id=s["user_id"], layer="L4", decision="allow",
                              event="refund_status_read", count=len(facts["refund_status"]))
        elif intent == "RETURN" and order is not None:
            result = self.tools.decide_refund(token, order, s.get("return_reason", "changed_mind"))
            req = result.request or {}
            facts["refund"] = {
                "outcome": result.decision.outcome, "reasons": result.decision.reasons,
                "supervisor_hitl": result.decision.supervisor_hitl, "existing": result.existing,
                "request_id": req.get("request_id"), "amount": req.get("amount", order.price),
                "status": req.get("status"),
            }
            self.audit.record(request_id=s["request_id"], user_id=s["user_id"], layer="L4",
                              decision="allow" if result.decision.outcome != "denied" else "deny",
                              event="refund_policy", outcome=result.decision.outcome, reasons=result.decision.reasons)
        elif intent == "INVENTORY":
            named = self.inventory_agent.for_text(token, s["redacted"])  # a product named in the message wins
            facts["inventory"] = named if named or order is None else self.inventory_agent.for_order(token, order)
        elif intent == "WISMO" and order is not None and order.status == "Processing":
            facts["inventory"] = self.inventory_agent.for_order(token, order)
        return {"facts": facts}

    def _retrieve(self, s: ChatState) -> ChatState:
        query = f"{s['intent'].lower()} {s['redacted']}"
        chunks = self.retriever.retrieve(query, user_id=s["user_id"], role=s["role"])
        context, instructions, kept, quarantined = self.spotlighter.wrap(self.retriever.as_documents(chunks))
        self.audit.record(request_id=s["request_id"], user_id=s["user_id"], layer="L3", decision="allow",
                          backend=self.retriever.backend, chunks=len(chunks), quarantined=quarantined)
        return {"policy_context": context, "spotlight_instructions": instructions, "sources": kept,
                "citations": [c.citation for c in chunks if c.citation not in quarantined]}

    def _draft(self, s: ChatState) -> ChatState:
        facts = s.get("facts") or {"intent": s["intent"], "order_id": s.get("order_id")}
        if s["intent"] == "GREETING":
            facts["greeting"] = greeting_kind(s["redacted"])
        canary = self.output.new_canary()
        text, provider = self.cx_agent.draft(
            message=s["redacted"], facts=facts, policy_context=s.get("policy_context", ""),
            spotlight_instructions=s.get("spotlight_instructions", ""), canary=canary, history=s.get("history"),
        )
        return {"facts": facts, "draft": text, "provider": provider, "canary": canary}

    def _output_rails(self, s: ChatState) -> ChatState:
        facts, text, actions = s["facts"], s["draft"], []
        safe = template(facts)

        def fallback(action: str, layer_event: bool = False) -> None:
            nonlocal text
            actions.append(action)
            text = safe
            if layer_event:
                self.audit.record(request_id=s["request_id"], user_id=s["user_id"], layer="L6", decision="block", reason=action)

        if self.output.canary_leaked(text, s["canary"]):                       # control 21
            fallback("canary_leak", layer_event=True)
        text, truncated = self.output.cap_length(text)                          # control 18 (sponge cap, after the canary scan)
        if truncated:
            actions.append("output_truncated")
        text, dlp = self.output.dlp(text)                                       # control 18
        if dlp:
            actions.append("dlp_redacted")
        text, links = self.output.strip_exfil_links(text)                       # control 19
        if links:
            actions.append("links_removed")
        facts_text = " ".join([json.dumps(facts, default=str), safe, *s.get("sources", [])])
        if self.output.ungrounded_facts(text, facts_text):                     # control 20 (ids / amounts)
            fallback("ungrounded_facts", layer_event=True)
        outcome = (facts.get("refund") or {}).get("outcome")
        if self.output.promises_refund(text) and outcome != "auto_approved" and not facts.get("status_only"):    # $50 cap at the output edge
            fallback("unauthorized_refund_promise", layer_event=True)
        score = self.output.groundedness(text, [facts_text, safe])
        if score < self.output.threshold and text != safe:                      # control 20 (lexical)
            fallback("low_groundedness")
        final = self.output.label(self.output.encode(text))                     # controls 22 + 23
        self.input_rails.gateway.record_output(s["user_id"], final)
        self.audit.record(request_id=s["request_id"], user_id=s["user_id"], layer="L6", decision="allow",
                          provider=s.get("provider"), actions=actions, groundedness=round(score, 2),
                          output_sha=sha(final))
        if s["intent"] in {"WISMO", "RETURN", "INVENTORY"}:
            self.memory_guard.validate("last_intent", s["intent"])
            self.db.memory_put(s["user_id"], "last_intent", s["intent"])
        # We asked "which order?": a bare order number in the next message continues this request.
        suggestions = [o["order_id"] for o in facts.get("recent_orders") or []] if not facts.get("order") else []
        if suggestions:
            self.memory_guard.validate("awaiting_order_for", s["intent"])
            self.db.memory_put(s["user_id"], "awaiting_order_for", s["intent"])
        else:
            self.db.memory_delete(s["user_id"], "awaiting_order_for")
        self.conversation.add_exchange(s["user_id"], s["redacted"], text)  # both already passed the rails
        return {"answer": final, "rail_actions": actions, "suggestions": suggestions}

    def _build(self):
        g = StateGraph(ChatState)
        g.add_node("input_rails", self._input_rails)
        g.add_node("classify", self._classify)
        g.add_node("gather", self._gather)
        g.add_node("retrieve", self._retrieve)
        g.add_node("draft", self._draft)
        g.add_node("output_rails", self._output_rails)
        g.add_edge(START, "input_rails")
        g.add_edge("input_rails", "classify")
        g.add_conditional_edges("classify", self._route, {"gather": "gather", "draft": "draft"})
        g.add_edge("gather", "retrieve")
        g.add_edge("retrieve", "draft")
        g.add_edge("draft", "output_rails")
        g.add_edge("output_rails", END)
        return g.compile()

    # ------------------------------------------------------------------ entry
    def handle(self, *, user_id: str, role: str, message: str) -> ChatResult:
        rid = uuid.uuid4().hex
        start = time.perf_counter()
        with tracer.start_as_current_span("retiq.chat") as span:
            span.set_attribute("retiq.request_id", rid)
            span.set_attribute("retiq.role", role)
            try:
                out = self.graph.invoke({"request_id": rid, "user_id": user_id, "role": role, "message": message})
                facts = out.get("facts") or {}
                result = ChatResult(
                    request_id=rid, answer=out["answer"], intent=out.get("intent"), provider=out.get("provider"),
                    refund=facts.get("refund"), citations=out.get("citations", []), rail_actions=out.get("rail_actions", []),
                    suggestions=out.get("suggestions", []),
                )
            except GuardrailViolation as v:
                self.audit.record(request_id=rid, user_id=user_id, layer=v.layer, decision="block", reason=v.code)
                result = ChatResult(request_id=rid, answer=BLOCK_MESSAGE.format(layer=v.layer, code=v.code),
                                    blocked=True, blocked_layer=v.layer, reason=v.code, ai_generated=False)
            except Exception as exc:  # noqa: BLE001 - fail closed, log the class name only
                self.audit.record(request_id=rid, user_id=user_id, layer="PIPELINE", decision="block",
                                  reason="internal_error", error=type(exc).__name__)
                result = ChatResult(request_id=rid, answer=BLOCK_MESSAGE.format(layer="PIPELINE", code="internal_error"),
                                    blocked=True, blocked_layer="PIPELINE", reason="internal_error", ai_generated=False)
            result.latency_ms = int((time.perf_counter() - start) * 1000)
            span.set_attribute("retiq.intent", result.intent or "")
            span.set_attribute("retiq.blocked", result.blocked)
            span.set_attribute("retiq.provider", result.provider or "template")
        return result

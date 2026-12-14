"""Unit tests for the three agents (LLM faked)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.agents.cx_resolution import CXResolutionAgent, template
from app.agents.intent_router import IntentRouterAgent
from app.llm_router import LLMUnavailableError


def _llm(text=None, error=None):
    calls = []

    def fn(messages, **kw):
        calls.append(kw)
        if error:
            raise error
        return SimpleNamespace(text=text, provider="claude")

    fn.calls = calls
    return fn


@pytest.mark.parametrize("text,intent", [
    ("Where is my order ORD-1001?", "WISMO"),
    ("my parcel is late", "WISMO"),
    ("I want to return ORD-1002", "RETURN"),
    ("the lamp arrived broken", "RETURN"),
    ("is the backpack in stock", "INVENTORY"),
    ("any alternative for the studio headphones?", "INVENTORY"),
    ("hello", "GREETING"),
    ("ORD-1003", "WISMO"),
])
def test_intent_rules_fast_path_skips_llm(text, intent):
    llm = _llm(error=AssertionError("LLM must not be called"))
    res = IntentRouterAgent(llm).classify(text)
    assert res.intent == intent and res.source == "rules" and llm.calls == []


def test_intent_extracts_order_id_and_reason():
    res = IntentRouterAgent(_llm()).classify("return ord-1003, it is damaged")
    assert res.order_id == "ORD-1003" and res.reason == "damaged"


def test_intent_uses_llm_with_intent_model_for_ambiguous_text():
    llm = _llm('{"intent": "INVENTORY", "confidence": 0.7}')
    res = IntentRouterAgent(llm).classify("do you guys carry mugs")
    assert res.intent == "INVENTORY" and res.source == "llm" and llm.calls[0]["purpose"] == "intent"


def test_intent_invalid_json_twice_defaults_to_out_of_scope():
    llm = _llm("I think it is about shoes")
    res = IntentRouterAgent(llm).classify("hmm product question")
    assert res.intent == "OUT_OF_SCOPE" and res.source == "default" and len(llm.calls) == 2


def test_intent_llm_down_defaults_safely():
    res = IntentRouterAgent(_llm(error=LLMUnavailableError("x"))).classify("something about a product")
    assert res.intent == "OUT_OF_SCOPE"


def test_memory_only_for_follow_ups():
    agent = IntentRouterAgent(_llm())
    assert agent.classify("where is it?", last_order_id="ORD-1001").order_id == "ORD-1001"
    assert agent.classify("is the backpack in stock", last_order_id="ORD-1001").order_id is None


def test_cx_agent_falls_back_to_template_when_llm_down():
    facts = {"intent": "WISMO", "order_id": "ORD-1001", "order": {
        "order_id": "ORD-1001", "item_name": "Wireless Headphones", "status": "Shipped",
        "carrier": "DemoExpress", "tracking_ref": "TRK-55101", "eta": "2026-12-14"}}
    text, provider = CXResolutionAgent(_llm(error=LLMUnavailableError("x"))).draft(
        message="where is it", facts=facts, policy_context="", spotlight_instructions="", canary="CANARY-1")
    assert provider is None and text == template(facts) and "TRK-55101" in text


def test_cx_agent_system_prompt_has_guidelines_and_canary():
    llm = _llm("Sure.")
    CXResolutionAgent(llm).draft(message="m", facts={"intent": "WISMO", "order_id": None}, policy_context="",
                                 spotlight_instructions="", canary="CANARY-abc")
    system = llm.calls[0]["system"]
    assert "Strativity" in system and "CANARY-abc" in system and llm.calls[0]["purpose"] == "resolution"


def test_templates_never_promise_pending_refunds():
    order = {"order_id": "ORD-1003", "item_name": "Running Shoes"}
    pending = template({"intent": "RETURN", "order_id": "ORD-1003", "order": order,
                        "refund": {"outcome": "needs_hitl", "amount": 120.0, "request_id": "RR-1"}})
    assert "supervisor will review" in pending and "approved" not in pending

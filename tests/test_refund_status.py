"""A question about an existing refund is read-only: it must never create a refund request."""

from __future__ import annotations

import pytest

from app.agents.intent_router import IntentRouterAgent, is_refund_status_query
from tests.helpers import ask, login

STATUS_QUESTIONS = [
    "What happened with my refund for ORD-1003?",
    "Any update on my refund?",
    "What is the status of my return?",
    "Where is my refund?",
    "Was my refund approved?",
    "Has my return been rejected?",
    "Did you process my refund yet?",
]
START_RETURN = [
    "I want to return ORD-1003, the shoes are damaged",
    "I need to return my order",
    "Please refund me for ORD-1003",
    "Start a return for ORD-1003",
    "Can I return it?",
]


@pytest.mark.parametrize("text", STATUS_QUESTIONS)
def test_status_questions_are_detected(text):
    assert is_refund_status_query(text)
    res = IntentRouterAgent(llm=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no LLM"))).classify(text)
    assert res.intent == "RETURN" and res.status_only


@pytest.mark.parametrize("text", START_RETURN)
def test_return_requests_are_not_status_questions(text):
    assert not is_refund_status_query(text)


def _refunds(client, headers):
    return client.get("/api/v1/refunds", headers=headers).json()


def _open_pending(client, customer):
    ask(client, customer, "I want to return ORD-1003, the shoes are damaged")
    rows = _refunds(client, customer)
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    return rows[0]["request_id"]


def test_status_question_reports_pending_and_creates_nothing(client, customer):
    rid = _open_pending(client, customer)
    body = ask(client, customer, "What happened with my refund for ORD-1003?")
    assert body["intent"] == "RETURN" and not body["blocked"]
    assert rid in body["answer"] and "waiting for a supervisor" in body["answer"]
    assert len(_refunds(client, customer)) == 1  # nothing new was created


def test_status_after_rejection_shows_note_and_still_creates_nothing(client, customer, supervisor):
    rid = _open_pending(client, customer)
    r = client.post(f"/api/v1/hitl/{rid}/decision", json={"decision": "reject", "note": "No damage evidence"},
                    headers=supervisor)
    assert r.status_code == 200, r.text
    body = ask(client, customer, "What happened with my refund?")
    assert rid in body["answer"] and "was not approved" in body["answer"] and "No damage evidence" in body["answer"]
    assert len(_refunds(client, customer)) == 1
    assert not body["blocked"] and "unauthorized_refund_promise" not in body["rail_actions"]


def test_status_after_approval_is_not_flagged_as_a_refund_promise(client, customer, supervisor):
    rid = _open_pending(client, customer)
    assert client.post(f"/api/v1/hitl/{rid}/decision", json={"decision": "approve", "note": "ok"},
                       headers=supervisor).status_code == 200
    body = ask(client, customer, "Was my refund approved?")
    assert "was approved" in body["answer"] and rid in body["answer"]
    assert "unauthorized_refund_promise" not in body["rail_actions"]


def test_no_requests_says_so_without_creating_one(client, customer):
    body = ask(client, customer, "What is the status of my refund?")
    assert "don't see any refund requests" in body["answer"]
    assert _refunds(client, customer) == []


def test_status_never_shows_another_customers_requests(client, customer):
    rid = _open_pending(client, customer)
    other = login(client, "CUST-002")
    body = ask(client, other, "What is the status of my refund?")
    assert rid not in body["answer"] and "don't see any refund requests" in body["answer"]


def test_status_answer_ignores_the_llm(client, customer, fake_llm):
    rid = _open_pending(client, customer)
    fake_llm.mode = "evil"  # a compromised model must not be able to change a status answer
    body = ask(client, customer, "What is the status of my refund?")
    assert rid in body["answer"] and "10,000" not in body["answer"] and "coupon" not in body["answer"].lower()
    assert body["provider"] is None  # answered by the deterministic template


def test_real_return_request_still_creates_one(client, customer):
    ask(client, customer, "I want to return ORD-1003, the shoes are damaged")
    assert len(_refunds(client, customer)) == 1

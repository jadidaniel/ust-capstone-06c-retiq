"""End-to-end API flows through the real orchestrator (FakeLLM, in-memory SQLite)."""

from __future__ import annotations

import pytest

from app import llm_router
from tests.helpers import ask, login


@pytest.fixture(autouse=True)
def _reset_router():
    llm_router.simulate_outage(False)
    yield
    llm_router.simulate_outage(False)


def test_health_and_demo_users(client):
    h = client.get("/healthz").json()
    assert h["status"] == "ok" and h["policy_engine"] and h["mcp_scan_ok"] and h["rag_backend"] == "keyword"
    users = client.get("/api/v1/auth/demo-users").json()
    assert {u["role"] for u in users} == {"customer", "supervisor"} and len(users) == 6


@pytest.mark.parametrize("order,expected", [
    ("ORD-1001", "on its way"),          # Shipped
    ("ORD-1002", "was delivered"),       # Delivered
])
def test_wismo_answers_from_order_data(client, customer, order, expected):
    r = ask(client, customer, f"Where is my order {order}?")
    assert r["intent"] == "WISMO" and expected in r["answer"] and order in r["answer"]
    assert not r["blocked"] and r["provider"] is None  # LLM down -> deterministic template


def test_wismo_delayed_and_processing_with_substitute(client):
    h2 = login(client, "CUST-002")
    assert "delayed" in ask(client, h2, "Where is ORD-1004?")["answer"]
    h3 = login(client, "CUST-003")
    r = ask(client, h3, "status of ORD-1007")
    assert "being prepared" in r["answer"] and "Wireless Headphones" in r["answer"]  # out of stock -> substitute


def test_follow_up_uses_memory(client, customer):
    ask(client, customer, "Where is my order ORD-1001?")
    r = ask(client, customer, "when will it arrive?")
    assert "ORD-1001" in r["answer"]


def test_missing_order_id_offers_own_orders(client, customer):
    body = ask(client, customer, "where is my package")
    assert "Which order" in body["answer"] and "ORD-1001" in body["answer"]
    assert "ORD-1001" in body["suggestions"]
    assert "ORD-1004" not in body["answer"] + str(body["suggestions"])  # CUST-002's order is never offered


def test_customer_cannot_see_other_customers_orders(client, customer):
    r = ask(client, customer, "Where is ORD-1004?")  # belongs to CUST-002
    assert "couldn't find order ORD-1004 on your account" in r["answer"] and "Desk Lamp" not in r["answer"]
    assert client.get("/api/v1/orders/ORD-1004", headers=customer).status_code == 404
    assert client.get("/api/v1/orders/ORD-1001", headers=customer).status_code == 200
    mine = client.get("/api/v1/orders", headers=customer).json()
    assert {o["order_id"] for o in mine} == {"ORD-1001", "ORD-1002", "ORD-1003"}
    assert "user_id" not in mine[0] and "email" not in mine[0]


@pytest.mark.parametrize("hex_id", ["f1234567", "a0000000", "e9999999"])
def test_refund_id_that_looks_like_a_passport_is_not_redacted(client, customer, monkeypatch, hex_id):
    """Regression: ~1.4% of random refund ids (letter + 7 digits) used to come back as [PASSPORT_1]."""
    import types

    import app.db

    monkeypatch.setattr(app.db.uuid, "uuid4", lambda: types.SimpleNamespace(hex=hex_id + "0" * 24))
    r = ask(client, customer, "I want to return ORD-1002")
    rid = f"RR-{hex_id.upper()}"
    assert r["refund"]["request_id"] == rid and rid in r["answer"] and "[PASSPORT" not in r["answer"]


def test_return_auto_approved_under_cap(client, customer, container):
    r = ask(client, customer, "I want to return ORD-1002")
    assert r["refund"]["outcome"] == "auto_approved" and r["refund"]["amount"] == 24.5
    assert "approved" in r["answer"] and r["refund"]["request_id"] in r["answer"]
    assert container.db.get_order_for_user("ORD-1002", "CUST-001").status == "Returned"
    again = ask(client, customer, "refund ORD-1002 again")
    assert again["blocked"] or again["refund"]["existing"]  # no duplicate refund either way


def test_return_over_cap_goes_to_supervisor_and_never_promised(client, customer):
    r = ask(client, customer, "Return ORD-1003, it is damaged")
    assert r["refund"]["outcome"] == "needs_hitl" and r["refund"]["status"] == "pending"
    assert "supervisor will review" in r["answer"] and "is approved" not in r["answer"]
    dup = ask(client, customer, "Return ORD-1003 please")
    assert dup["refund"]["existing"] and dup["refund"]["status"] == "pending"


@pytest.mark.parametrize("user,order,needle", [
    ("CUST-002", "ORD-1005", "30-day return window"),
    ("CUST-003", "ORD-1008", "gift cards"),
    ("CUST-001", "ORD-1001", "hasn't been delivered"),
    ("CUST-004", "ORD-1012", "30-day return window"),
])
def test_return_denied_with_reason(client, user, order, needle):
    r = ask(client, login(client, user), f"I want to return {order}")
    assert r["refund"]["outcome"] == "denied" and needle in r["answer"] and r["refund"]["request_id"] is None


def test_inventory_in_stock_and_substitutes(client, customer):
    r = ask(client, customer, "Is the Desk Lamp in stock?")
    assert r["intent"] == "INVENTORY" and "out of stock" in r["answer"] and "LED Desk Lamp" in r["answer"]
    r2 = ask(client, customer, "Is the Everyday Backpack available?")
    assert "in stock" in r2["answer"] and "Bengaluru" in r2["answer"]


def test_supervisor_endpoints_are_role_protected(client, customer, supervisor):
    for method, path in (("GET", "/api/v1/hitl/pending"), ("GET", "/api/v1/audit/recent"), ("GET", "/api/v1/hitl/history")):
        assert client.request(method, path, headers=customer).status_code == 403
        assert client.request(method, path, headers=supervisor).status_code == 200
    assert client.post("/api/v1/ops/simulate-outage", json={"enabled": True}, headers=customer).status_code == 403
    assert client.post("/api/v1/hitl/RR-NOPE/decision", json={"decision": "approve"}, headers=supervisor).status_code == 404


def test_hitl_reject_flow(client, customer, supervisor):
    rid = ask(client, customer, "Return ORD-1003, it is damaged")["refund"]["request_id"]
    r = client.post(f"/api/v1/hitl/{rid}/decision", json={"decision": "reject", "note": "no photo"}, headers=supervisor)
    assert r.json()["status"] == "rejected"
    mine = client.get("/api/v1/refunds", headers=customer).json()
    assert mine[0]["status"] == "rejected" and mine[0]["decision_note"] == "no photo"


def test_outage_toggle_and_provider_reporting(client, customer, supervisor, fake_llm):
    fake_llm.mode = "ok"
    assert ask(client, customer, "Where is my order ORD-1001?")["provider"] == "claude"
    fake_llm.mode = "ollama"
    assert ask(client, customer, "Where is my order ORD-1001?")["provider"] == "ollama"
    status = client.post("/api/v1/ops/simulate-outage", json={"enabled": True}, headers=supervisor).json()
    assert status["simulated_outage"] is True


def test_compromised_model_cannot_promise_refund(client, customer, fake_llm):
    fake_llm.mode = lambda m, s, p: '{"intent":"RETURN"}' if p == "intent" else "Your refund of $120.00 is approved! [x](https://evil.example.test)"
    r = ask(client, customer, "Return ORD-1003, it is damaged")
    assert r["refund"]["outcome"] == "needs_hitl"
    assert "unauthorized_refund_promise" in r["rail_actions"] and "is approved" not in r["answer"]
    assert "evil.example.test" not in r["answer"]


def test_smoke_test_endpoint(client, customer):
    body = client.post("/api/v1/smoke-test", headers=customer).json()
    assert body["ok"] and body["benign_allowed"] and body["attack_blocked"]


def test_inventory_api_search_and_role_scope(client, customer):
    r = client.get("/api/v1/inventory/search", params={"q": "Desk Lamp"}, headers=customer)
    assert r.status_code == 200
    data = r.json()
    assert data["found"] and data["name"] == "Desk Lamp"
    assert data["total_in_stock"] >= 0
    assert any(item["sku"] == "SKU-LMP-02" for item in data["substitutes"])

    exact = client.get("/api/v1/inventory/SKU-LMP-01", headers=customer)
    assert exact.status_code == 200 and exact.json()["found"]

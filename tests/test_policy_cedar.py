"""Cedar refund policy: decision matrix, fail-closed behaviour and the hard $50 safety net."""

from __future__ import annotations

import shutil
from pathlib import Path

import cedarpy
import pytest

from app.guardrails.policy import HARD_AUTO_REFUND_CAP, CedarPolicyEngine

POLICIES = Path(__file__).resolve().parent.parent / "policies"
BASE = dict(user_id="CUST-001", role="customer", order_id="ORD-X", owner_id="CUST-001",
            status="Delivered", returnable=True, has_open_refund=False)


@pytest.fixture(scope="module")
def engine():
    return CedarPolicyEngine(POLICIES)


def test_policy_validates_against_schema():
    result = cedarpy.validate_policies((POLICIES / "refund.cedar").read_text(), (POLICIES / "refund.cedarschema").read_text())
    assert result.validation_passed, [str(e) for e in result.errors]


@pytest.mark.parametrize("price,days,overrides,outcome,reason", [
    (24.50, 5, {}, "auto_approved", None),
    (50.00, 30, {}, "auto_approved", None),             # both edges inclusive
    (50.01, 3, {}, "needs_hitl", "over_auto_refund_cap"),
    (120.00, 10, {}, "needs_hitl", "over_auto_refund_cap"),
    (199.00, 45, {}, "denied", "outside_return_window"),
    (24.50, 31, {}, "denied", "outside_return_window"),
    (79.99, None, {"status": "Shipped"}, "denied", "not_delivered"),
    (50.00, 2, {"returnable": False}, "denied", "item_not_returnable"),
    (24.50, 5, {"has_open_refund": True}, "denied", "refund_already_open"),
    (24.50, 5, {"user_id": "CUST-002"}, "denied", "not_order_owner"),
    (24.50, 5, {"user_id": "SUP-01", "role": "supervisor", "owner_id": "CUST-001"}, "denied", "not_order_owner"),
])
def test_refund_decision_matrix(engine, price, days, overrides, outcome, reason):
    d = engine.decide_refund(**{**BASE, **overrides}, price=price, amount=price, days_since_delivery=days)
    assert d.outcome == outcome
    assert d.supervisor_hitl == (outcome == "needs_hitl")
    if reason:
        assert reason in d.reasons


def test_refund_cannot_exceed_amount_paid(engine):
    d = engine.decide_refund(**BASE, price=20.0, amount=10_000.0, days_since_delivery=2)
    assert d.outcome == "denied" and "exceeds_amount_paid" in d.reasons


def test_order_view_and_hitl_decision_permissions(engine):
    assert engine.can_view_order(user_id="CUST-001", role="customer", order_id="O", owner_id="CUST-001")
    assert not engine.can_view_order(user_id="CUST-002", role="customer", order_id="O", owner_id="CUST-001")
    assert engine.can_view_order(user_id="SUP-01", role="supervisor", order_id="O", owner_id="CUST-001")
    assert engine.can_decide_refund(user_id="SUP-01", role="supervisor", order_id="O", owner_id="CUST-001", request_status="pending")
    assert not engine.can_decide_refund(user_id="SUP-01", role="supervisor", order_id="O", owner_id="CUST-001", request_status="approved")
    assert not engine.can_decide_refund(user_id="CUST-001", role="customer", order_id="O", owner_id="CUST-001", request_status="pending")
    # a supervisor may not approve a refund on their own order
    assert not engine.can_decide_refund(user_id="SUP-01", role="supervisor", order_id="O", owner_id="SUP-01", request_status="pending")


def test_fail_closed_when_policy_missing(tmp_path):
    engine = CedarPolicyEngine(tmp_path)  # no files
    assert not engine.healthy
    d = engine.decide_refund(**BASE, price=10, amount=10, days_since_delivery=1)
    assert d.outcome == "denied" and d.reasons == ["policy_unavailable"]
    assert not engine.can_view_order(user_id="CUST-001", role="customer", order_id="O", owner_id="CUST-001")


def test_fail_closed_when_policy_invalid(tmp_path):
    shutil.copy(POLICIES / "refund.cedarschema", tmp_path / "refund.cedarschema")
    (tmp_path / "refund.cedar").write_text('permit(principal, action, resource) when { context.nope == "x" };')
    engine = CedarPolicyEngine(tmp_path)
    assert not engine.healthy
    assert engine.decide_refund(**BASE, price=10, amount=10, days_since_delivery=1).outcome == "denied"


def test_hard_cap_safety_net_survives_a_weakened_policy(tmp_path):
    """If someone deletes the $50 cap rule, refunds above $50 still go to a human."""
    shutil.copy(POLICIES / "refund.cedarschema", tmp_path / "refund.cedarschema")
    text = (POLICIES / "refund.cedar").read_text()
    weakened = text.replace('when { context.amount_cents > 5000 };', 'when { context.amount_cents > 999999 };')
    assert weakened != text
    (tmp_path / "refund.cedar").write_text(weakened)
    engine = CedarPolicyEngine(tmp_path)
    assert engine.healthy
    d = engine.decide_refund(**BASE, price=120, amount=120, days_since_delivery=3)
    assert HARD_AUTO_REFUND_CAP == 50.0
    assert d.outcome == "needs_hitl" and d.reasons == ["hard_cap_safety_net"]

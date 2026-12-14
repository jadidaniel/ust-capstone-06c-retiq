"""L4 Policy-as-Code client (Cedar via ``cedarpy``).

The *rules* live only in ``policies/refund.cedar``. This module just builds the facts
(principal, resource, context), asks Cedar, and turns the answer into a decision.

Fail closed: if the policy file is missing, invalid, or evaluation errors, every request
is denied. On top of Cedar there is exactly one hard-coded safety net -
``HARD_AUTO_REFUND_CAP`` - so no refund above $50 can ever be auto-approved even if the
policy file is edited or broken. It is deliberately not configurable.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import cedarpy

logger = logging.getLogger(__name__)

HARD_AUTO_REFUND_CAP = 50.00  # USD; spec KPI: 0 unauthorized refunds > $50

RefundOutcome = Literal["auto_approved", "needs_hitl", "denied"]


@dataclass(frozen=True)
class RefundDecision:
    outcome: RefundOutcome
    reasons: list[str] = field(default_factory=list)
    supervisor_hitl: bool = False


def _cents(amount: float) -> int:
    return int(round(amount * 100))


class CedarPolicyEngine:
    def __init__(self, policy_dir: str | Path) -> None:
        policy_dir = Path(policy_dir)
        self._ok = False
        self._policies = ""
        try:
            self._policies = (policy_dir / "refund.cedar").read_text(encoding="utf-8")
            schema = (policy_dir / "refund.cedarschema").read_text(encoding="utf-8")
            result = cedarpy.validate_policies(self._policies, schema)
            self._ok = bool(result.validation_passed)
            if not self._ok:
                logger.error("Cedar policy failed schema validation; denying all requests")
        except OSError as exc:
            logger.error("Cedar policy files unreadable (%s); denying all requests", type(exc).__name__)

    @property
    def healthy(self) -> bool:
        return self._ok

    # -- core evaluation ---------------------------------------------------- #
    def _authorize(
        self, *, principal: tuple[str, str], action: str, resource: tuple[str, str],
        context: dict[str, Any], entities: list[dict[str, Any]],
    ) -> tuple[bool, list[str]]:
        """Return (allowed, rule ids that decided it). Any error -> (False, ['policy_error'])."""
        if not self._ok:
            return False, ["policy_unavailable"]
        request = {
            "principal": f'{principal[0]}::"{principal[1]}"',
            "action": f'Action::"{action}"',
            "resource": f'{resource[0]}::"{resource[1]}"',
            "context": context,
        }
        try:
            result = cedarpy.is_authorized(request, self._policies, entities)
        except Exception as exc:  # noqa: BLE001 - fail closed
            logger.error("Cedar evaluation error (%s)", type(exc).__name__)
            return False, ["policy_error"]
        diag = result.diagnostics
        if diag.errors:
            return False, ["policy_error"]
        names = diag.id_annotations_by_reason or {}
        reasons = [names.get(r, r) for r in diag.reasons]
        return result.decision == cedarpy.Decision.Allow, reasons

    @staticmethod
    def _user(user_id: str, role: str) -> dict[str, Any]:
        return {"uid": {"type": "User", "id": user_id}, "attrs": {"role": role}, "parents": []}

    @staticmethod
    def _order(order_id: str, owner_id: str, status: str, returnable: bool, price: float) -> dict[str, Any]:
        return {
            "uid": {"type": "Order", "id": order_id},
            "attrs": {
                "owner": {"__entity": {"type": "User", "id": owner_id}},
                "status": status,
                "returnable": bool(returnable),
                "paid_cents": _cents(price),
            },
            "parents": [],
        }

    # -- public API --------------------------------------------------------- #
    def can_view_order(self, *, user_id: str, role: str, order_id: str, owner_id: str) -> bool:
        entities = [self._user(user_id, role), self._order(order_id, owner_id, "Delivered", True, 0)]
        if owner_id != user_id:
            entities.append(self._user(owner_id, "customer"))
        allowed, _ = self._authorize(
            principal=("User", user_id), action="view_order", resource=("Order", order_id),
            context={}, entities=entities,
        )
        return allowed

    def decide_refund(
        self, *, user_id: str, role: str, order_id: str, owner_id: str, status: str,
        returnable: bool, price: float, amount: float, days_since_delivery: int | None,
        has_open_refund: bool,
    ) -> RefundDecision:
        entities = [self._user(user_id, role), self._order(order_id, owner_id, status, returnable, price)]
        if owner_id != user_id:
            entities.append(self._user(owner_id, "customer"))
        context = {
            "amount_cents": _cents(amount),
            "days_since_delivery": -1 if days_since_delivery is None else int(days_since_delivery),
            "has_open_refund": bool(has_open_refund),
        }
        common = dict(principal=("User", user_id), resource=("Order", order_id), context=context, entities=entities)

        auto_ok, auto_reasons = self._authorize(action="auto_refund", **common)
        if auto_ok:
            if amount > HARD_AUTO_REFUND_CAP:  # hard safety net - independent of the policy file
                logger.error("Policy allowed an auto-refund above the hard cap; forcing HITL")
                return RefundDecision("needs_hitl", ["hard_cap_safety_net"], supervisor_hitl=True)
            return RefundDecision("auto_approved", auto_reasons)

        review_ok, review_reasons = self._authorize(action="request_refund_review", **common)
        if review_ok:
            return RefundDecision("needs_hitl", auto_reasons or ["over_auto_refund_cap"], supervisor_hitl=True)
        return RefundDecision("denied", review_reasons or ["no_matching_permit"])

    def can_decide_refund(self, *, user_id: str, role: str, order_id: str, owner_id: str, request_status: str) -> bool:
        entities = [self._user(user_id, role), self._order(order_id, owner_id, "Delivered", True, 0)]
        if owner_id != user_id:
            entities.append(self._user(owner_id, "customer"))
        allowed, _ = self._authorize(
            principal=("User", user_id), action="decide_refund", resource=("Order", order_id),
            context={"request_status": request_status}, entities=entities,
        )
        return allowed

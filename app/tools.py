"""Agent tools. Every tool:

1. passes the L5 sandbox allow-list check,
2. verifies the OBO token (L4 control 12) for the scope it needs - the acting user id is
   taken from the *token*, so an agent cannot be tricked into acting for someone else
   (confused deputy),
3. scopes every data read to that user (customers) and asks Cedar before any refund.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.db import Order, RetailDB
from app.guardrails.middleware import GuardrailViolation, OBOTokenService, SandboxChecker
from app.guardrails.policy import CedarPolicyEngine, RefundDecision

TOOL_NAMES = ("lookup_order", "list_my_orders", "check_inventory", "decide_refund")


@dataclass
class RefundResult:
    decision: RefundDecision
    request: dict[str, Any] | None
    existing: bool = False


class RetailTools:
    def __init__(self, db: RetailDB, obo: OBOTokenService, policy: CedarPolicyEngine, sandbox: SandboxChecker) -> None:
        self.db, self.obo, self.policy, self.sandbox = db, obo, policy, sandbox

    def _enter(self, tool: str, token: str, scope: str, **args: Any) -> dict[str, Any]:
        self.sandbox.check({"tool": tool, "args": args})
        return self.obo.verify(token, required_scope=scope)

    def lookup_order(self, token: str, order_id: str) -> Order | None:
        claims = self._enter("lookup_order", token, "orders:read", order_id=order_id)
        user_id, role = claims["sub"], claims.get("role", "customer")
        if role == "supervisor" and "orders:read_any" in claims.get("scp", []):
            order = self.db.get_order_any(order_id)
        else:
            order = self.db.get_order_for_user(order_id, user_id)  # OBO: owner filter in SQL
        if order and not self.policy.can_view_order(user_id=user_id, role=role, order_id=order.order_id, owner_id=order.user_id):
            raise GuardrailViolation("L4", "policy_denied_view")
        return order

    def list_my_orders(self, token: str) -> list[Order]:
        claims = self._enter("list_my_orders", token, "orders:read")
        return self.db.list_orders_for_user(claims["sub"])

    def check_inventory(self, token: str, sku: str, preferred_warehouse: str | None = None) -> dict[str, Any]:
        self._enter("check_inventory", token, "inventory:read", sku=sku)
        product = self.db.get_product(sku)
        if not product:
            return {"found": False}
        stock = self.db.stock_by_warehouse(sku)
        in_stock = [s for s in stock if s["qty_on_hand"] > 0]
        if preferred_warehouse:
            in_stock.sort(key=lambda s: (s["warehouse_id"] != preferred_warehouse, -s["qty_on_hand"]))
        substitutes = []
        if not in_stock:
            for alt in product["substitute_skus"]:
                alt_p = self.db.get_product(alt)
                alt_stock = [s for s in self.db.stock_by_warehouse(alt) if s["qty_on_hand"] > 0]
                if alt_p and alt_stock:
                    substitutes.append({"sku": alt, "name": alt_p["name"], "price": alt_p["price"], "warehouses": alt_stock})
        return {
            "found": True, "sku": sku, "name": product["name"], "price": product["price"],
            "total_in_stock": sum(s["qty_on_hand"] for s in stock),
            "warehouses_with_stock": in_stock, "substitutes": substitutes,
        }

    def decide_refund(self, token: str, order: Order, reason: str) -> RefundResult:
        claims = self._enter("decide_refund", token, "refund:request", order_id=order.order_id)
        user_id, role = claims["sub"], claims.get("role", "customer")
        existing = self.db.find_open_refund(order.order_id)
        decision = self.policy.decide_refund(
            user_id=user_id, role=role, order_id=order.order_id, owner_id=order.user_id,
            status=order.status, returnable=order.returnable, price=order.price, amount=order.price,
            days_since_delivery=order.days_since_delivery(), has_open_refund=existing is not None,
        )
        if existing is not None:
            return RefundResult(decision, existing, existing=True)
        if decision.outcome == "denied":
            return RefundResult(decision, None)
        request = self.db.create_refund(
            order_id=order.order_id, user_id=user_id, amount=order.price, reason=reason,
            policy_decision=decision.outcome, policy_reasons=decision.reasons,
        )
        return RefundResult(decision, request)

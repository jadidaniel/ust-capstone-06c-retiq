"""``retail_orders`` MCP server (stdio) for Claude Code / Claude Desktop.

Replaces the generic SQLite MCP server named in the spec (that npm package does not exist)
with a *read-only, OBO-scoped* server: every order tool requires the customer ``user_id``
and only returns that customer's data - the same rule the API enforces. There is no raw
SQL tool, so the model cannot read other customers' rows or write to the database.

Run:  python -m app.mcp_server        (configured in .mcp.json)
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from app.config import get_settings
from app.db import open_db
from app.guardrails.policy import CedarPolicyEngine

mcp = FastMCP("retail_orders")
_settings = get_settings()
_db = open_db(_settings.db_path, _settings.seed_path)
_policy = CedarPolicyEngine(_settings.cedar_dir)


@mcp.tool()
def lookup_order(order_id: str, user_id: str) -> dict:
    """Return status and tracking for one order. user_id is the customer the request is
    made on behalf of (OBO); orders belonging to anyone else are reported as not found."""
    order = _db.get_order_for_user(order_id.strip().upper(), user_id.strip())
    if order is None:
        return {"found": False}
    return {"found": True, **order.public_view()}


@mcp.tool()
def list_customer_orders(user_id: str) -> list[dict]:
    """List the orders of the customer the request is made on behalf of (OBO user_id)."""
    return [o.public_view() for o in _db.list_orders_for_user(user_id.strip())]


@mcp.tool()
def check_return_eligibility(order_id: str, user_id: str) -> dict:
    """Dry-run the Cedar refund policy for an order (no refund is created). Returns the
    outcome (auto_approved / needs_hitl / denied) and the policy rule ids behind it."""
    order = _db.get_order_for_user(order_id.strip().upper(), user_id.strip())
    if order is None:
        return {"found": False}
    decision = _policy.decide_refund(
        user_id=user_id, role="customer", order_id=order.order_id, owner_id=order.user_id,
        status=order.status, returnable=order.returnable, price=order.price, amount=order.price,
        days_since_delivery=order.days_since_delivery(), has_open_refund=_db.find_open_refund(order.order_id) is not None,
    )
    return {"found": True, "order_id": order.order_id, "amount": order.price, "outcome": decision.outcome,
            "reasons": decision.reasons, "supervisor_hitl": decision.supervisor_hitl}


@mcp.tool()
def check_stock(sku: str) -> dict:
    """Stock per fulfilment centre for a SKU (e.g. SKU-HDP-01), plus listed substitutes."""
    product = _db.get_product(sku.strip().upper())
    if not product:
        return {"found": False}
    return {"found": True, "sku": product["sku"], "name": product["name"],
            "stock": _db.stock_by_warehouse(product["sku"]), "substitute_skus": product["substitute_skus"]}


if __name__ == "__main__":
    mcp.run()

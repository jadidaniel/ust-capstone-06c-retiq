"""InventoryAgent - finds stock across fulfilment centres and in-stock substitutes.

Fully deterministic (database + rules); it never needs the LLM. The order's original
warehouse is preferred, then the centre with the most stock.
"""

from __future__ import annotations

from typing import Any

from app.db import Order, RetailDB
from app.tools import RetailTools


class InventoryAgent:
    def __init__(self, tools: RetailTools, db: RetailDB) -> None:
        self.tools, self.db = tools, db

    def for_order(self, token: str, order: Order) -> dict[str, Any]:
        return self.tools.check_inventory(token, order.sku, preferred_warehouse=order.warehouse_id)

    def for_text(self, token: str, text: str) -> dict[str, Any] | None:
        product = self.db.find_product(text)
        if not product:
            return None
        return self.tools.check_inventory(token, product["sku"])

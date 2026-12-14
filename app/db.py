"""SQLite data layer for orders, inventory, users and the HITL refund queue.

OBO rule: every customer-facing read takes the *verified* ``user_id`` and filters on it in
SQL (``WHERE order_id = ? AND user_id = ?``). A customer asking for someone else's order
gets ``None`` - indistinguishable from "does not exist", so order IDs cannot be probed.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    email TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('customer', 'supervisor'))
);
CREATE TABLE IF NOT EXISTS warehouses (
    warehouse_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    city TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    sku TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    price REAL NOT NULL,
    returnable INTEGER NOT NULL,
    substitute_skus TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS inventory (
    sku TEXT NOT NULL REFERENCES products(sku),
    warehouse_id TEXT NOT NULL REFERENCES warehouses(warehouse_id),
    qty_on_hand INTEGER NOT NULL,
    PRIMARY KEY (sku, warehouse_id)
);
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(user_id),
    sku TEXT NOT NULL REFERENCES products(sku),
    quantity INTEGER NOT NULL,
    price REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('Processing', 'Shipped', 'Delayed', 'Delivered', 'Returned')),
    order_date TEXT NOT NULL,
    delivered_date TEXT,
    eta TEXT,
    carrier TEXT,
    tracking_ref TEXT,
    warehouse_id TEXT REFERENCES warehouses(warehouse_id)
);
CREATE TABLE IF NOT EXISTS refund_requests (
    request_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(order_id),
    user_id TEXT NOT NULL REFERENCES users(user_id),
    amount REAL NOT NULL,
    reason TEXT NOT NULL,
    policy_decision TEXT NOT NULL CHECK (policy_decision IN ('auto_approved', 'needs_hitl', 'denied')),
    policy_reasons TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL CHECK (status IN ('approved', 'pending', 'rejected')),
    decided_by TEXT,
    decision_note TEXT,
    decided_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversation_memory (
    user_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id);
CREATE INDEX IF NOT EXISTS idx_refunds_status ON refund_requests(status);
"""

_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Order:
    order_id: str
    user_id: str
    sku: str
    item_name: str
    category: str
    returnable: bool
    quantity: int
    price: float
    status: str
    order_date: str
    delivered_date: str | None
    eta: str | None
    carrier: str | None
    tracking_ref: str | None
    warehouse_id: str | None

    def days_since_delivery(self, today: date | None = None) -> int | None:
        if not self.delivered_date:
            return None
        return ((today or date.today()) - date.fromisoformat(self.delivered_date)).days

    def public_view(self) -> dict[str, Any]:
        """Fields safe to show the owning customer (no internal ids beyond the order)."""
        return {
            "order_id": self.order_id,
            "item_name": self.item_name,
            "quantity": self.quantity,
            "price": self.price,
            "status": self.status,
            "order_date": self.order_date,
            "delivered_date": self.delivered_date,
            "eta": self.eta,
            "carrier": self.carrier,
            "tracking_ref": self.tracking_ref,
        }


class RetailDB:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # One shared connection guarded by a lock: fine for a demo-scale API and lets
        # ":memory:" databases work in tests.
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with _lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def close(self) -> None:
        self._conn.close()

    # -- seeding ------------------------------------------------------------ #
    def is_seeded(self) -> bool:
        return self._conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] > 0

    def seed(self, seed_file: str | Path, today: date | None = None) -> None:
        """Load synthetic data; day offsets become real dates relative to ``today``."""
        data = json.loads(Path(seed_file).read_text(encoding="utf-8"))
        today = today or date.today()

        def day(offset: int | None, sign: int = -1) -> str | None:
            return None if offset is None else (today + timedelta(days=sign * offset)).isoformat()

        with self._tx() as c:
            for t in ("refund_requests", "conversation_memory", "orders", "inventory", "products", "warehouses", "users"):
                c.execute(f"DELETE FROM {t}")  # noqa: S608 - fixed table names
            c.executemany(
                "INSERT INTO users VALUES (:user_id, :display_name, :email, :role)", data["users"]
            )
            c.executemany("INSERT INTO warehouses VALUES (:warehouse_id, :name, :city)", data["warehouses"])
            c.executemany(
                "INSERT INTO products VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (p["sku"], p["name"], p["category"], p["price"], int(p["returnable"]), json.dumps(p["substitute_skus"]))
                    for p in data["products"]
                ],
            )
            c.executemany("INSERT INTO inventory VALUES (:sku, :warehouse_id, :qty_on_hand)", data["inventory"])
            c.executemany(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        o["order_id"], o["user_id"], o["sku"], o["quantity"], o["price"], o["status"],
                        day(o["ordered_days_ago"]), day(o["delivered_days_ago"]), day(o["eta_in_days"], +1),
                        o["carrier"], o["tracking_ref"], o["warehouse_id"],
                    )
                    for o in data["orders"]
                ],
            )

    # -- users -------------------------------------------------------------- #
    def get_user(self, user_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    def list_users(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute("SELECT user_id, display_name, role FROM users ORDER BY user_id")]

    # -- orders (OBO-scoped) ------------------------------------------------ #
    _ORDER_SQL = """
        SELECT o.*, p.name AS item_name, p.category, p.returnable
        FROM orders o JOIN products p ON p.sku = o.sku
    """

    @staticmethod
    def _order(row: sqlite3.Row) -> Order:
        d = dict(row)
        return Order(
            order_id=d["order_id"], user_id=d["user_id"], sku=d["sku"], item_name=d["item_name"],
            category=d["category"], returnable=bool(d["returnable"]), quantity=d["quantity"],
            price=d["price"], status=d["status"], order_date=d["order_date"],
            delivered_date=d["delivered_date"], eta=d["eta"], carrier=d["carrier"],
            tracking_ref=d["tracking_ref"], warehouse_id=d["warehouse_id"],
        )

    def get_order_for_user(self, order_id: str, user_id: str) -> Order | None:
        row = self._conn.execute(
            self._ORDER_SQL + " WHERE o.order_id = ? AND o.user_id = ?", (order_id, user_id)
        ).fetchone()
        return self._order(row) if row else None

    def get_order_any(self, order_id: str) -> Order | None:
        """Supervisor-only path (callers must have checked the role via policy)."""
        row = self._conn.execute(self._ORDER_SQL + " WHERE o.order_id = ?", (order_id,)).fetchone()
        return self._order(row) if row else None

    def list_orders_for_user(self, user_id: str) -> list[Order]:
        rows = self._conn.execute(self._ORDER_SQL + " WHERE o.user_id = ? ORDER BY o.order_id", (user_id,))
        return [self._order(r) for r in rows]

    def mark_returned(self, order_id: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE orders SET status = 'Returned' WHERE order_id = ?", (order_id,))

    # -- products / inventory ---------------------------------------------- #
    def get_product(self, sku: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["returnable"] = bool(d["returnable"])
        d["substitute_skus"] = json.loads(d["substitute_skus"])
        return d

    def find_product(self, text: str) -> dict[str, Any] | None:
        """Best-effort product match by SKU or name words (for 'is X in stock?')."""
        lowered = text.lower()
        for row in self._conn.execute("SELECT sku, name FROM products ORDER BY length(name) DESC"):
            if row["sku"].lower() in lowered or row["name"].lower() in lowered:
                return self.get_product(row["sku"])
        return None

    def stock_by_warehouse(self, sku: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """SELECT i.warehouse_id, w.city, i.qty_on_hand FROM inventory i
               JOIN warehouses w ON w.warehouse_id = i.warehouse_id
               WHERE i.sku = ? ORDER BY i.qty_on_hand DESC""",
            (sku,),
        )
        return [dict(r) for r in rows]

    # -- refund queue (HITL) ------------------------------------------------ #
    def find_open_refund(self, order_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM refund_requests WHERE order_id = ? AND status IN ('pending', 'approved') "
            "ORDER BY created_at DESC LIMIT 1",
            (order_id,),
        ).fetchone()
        return self._refund(row) if row else None

    def create_refund(
        self, *, order_id: str, user_id: str, amount: float, reason: str,
        policy_decision: str, policy_reasons: list[str],
    ) -> dict[str, Any]:
        status = {"auto_approved": "approved", "needs_hitl": "pending", "denied": "rejected"}[policy_decision]
        rid = f"RR-{uuid.uuid4().hex[:8].upper()}"
        decided_by = "policy:auto" if status != "pending" else None
        with self._tx() as c:
            c.execute(
                "INSERT INTO refund_requests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rid, order_id, user_id, amount, reason, policy_decision, json.dumps(policy_reasons),
                    status, decided_by, None, _now() if decided_by else None, _now(),
                ),
            )
        if status == "approved":
            self.mark_returned(order_id)
        return self.get_refund(rid)  # type: ignore[return-value]

    @staticmethod
    def _refund(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["policy_reasons"] = json.loads(d["policy_reasons"])
        return d

    def get_refund(self, request_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM refund_requests WHERE request_id = ?", (request_id,)).fetchone()
        return self._refund(row) if row else None

    def list_refunds(self, status: str | None = None, user_id: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM refund_requests WHERE 1=1", []
        if status:
            sql, args = sql + " AND status = ?", args + [status]
        if user_id:
            sql, args = sql + " AND user_id = ?", args + [user_id]
        return [self._refund(r) for r in self._conn.execute(sql + " ORDER BY created_at DESC", args)]

    def decide_refund(self, request_id: str, *, approve: bool, supervisor_id: str, note: str) -> dict[str, Any]:
        with self._tx() as c:
            cur = c.execute(
                "UPDATE refund_requests SET status = ?, decided_by = ?, decision_note = ?, decided_at = ? "
                "WHERE request_id = ? AND status = 'pending'",
                ("approved" if approve else "rejected", supervisor_id, note[:500], _now(), request_id),
            )
            if cur.rowcount != 1:
                raise ValueError("refund request is not pending")
        refund = self.get_refund(request_id)
        if approve and refund:
            self.mark_returned(refund["order_id"])
        return refund  # type: ignore[return-value]

    # -- conversation memory (validated writes, erasable) ------------------- #
    def memory_get(self, user_id: str, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM conversation_memory WHERE user_id = ? AND key = ?", (user_id, key)
        ).fetchone()
        return row["value"] if row else None

    def memory_put(self, user_id: str, key: str, value: str) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO conversation_memory VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (user_id, key, value, _now()),
            )

    def memory_delete(self, user_id: str, key: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM conversation_memory WHERE user_id = ? AND key = ?", (user_id, key))

    def erase_user_memory(self, user_id: str) -> int:
        with self._tx() as c:
            return c.execute("DELETE FROM conversation_memory WHERE user_id = ?", (user_id,)).rowcount


def open_db(path: str | Path, seed_file: str | Path | None = None) -> RetailDB:
    db = RetailDB(path)
    if seed_file and not db.is_seeded():
        db.seed(seed_file)
    return db

"""API contract (request / response models). Shared by FastAPI, the UI and tests."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class DemoLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(pattern=r"^(CUST-\d{3}|SUP-\d{2})$")


class TokenResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    user_id: str
    role: str
    display_name: str


class DemoUser(BaseModel):
    user_id: str
    display_name: str
    role: str


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # user_id / role are never accepted from the body
    message: str = Field(min_length=1, max_length=2000)


class RefundInfo(BaseModel):
    outcome: Literal["auto_approved", "needs_hitl", "denied"]
    reasons: list[str] = []
    supervisor_hitl: bool = False
    existing: bool = False
    request_id: str | None = None
    amount: float | None = None
    status: str | None = None


class ChatResponse(BaseModel):
    request_id: str
    intent: str | None
    answer: str
    ai_generated: bool
    provider: str | None = Field(description="claude | ollama | null when answered by a deterministic template")
    blocked: bool
    blocked_layer: str | None = None
    reason: str | None = None
    refund: RefundInfo | None = None
    citations: list[str] = []
    rail_actions: list[str] = []
    suggestions: list[str] = Field(default=[], description="quick replies, e.g. the customer's order ids to pick from")
    latency_ms: int


class OrderView(BaseModel):
    order_id: str
    item_name: str
    quantity: int
    price: float
    status: str
    order_date: str
    delivered_date: str | None
    eta: str | None
    carrier: str | None
    tracking_ref: str | None


class RefundRequestView(BaseModel):
    request_id: str
    order_id: str
    user_id: str
    amount: float
    reason: str
    policy_decision: str
    policy_reasons: list[str]
    status: str
    decided_by: str | None
    decision_note: str | None
    decided_at: str | None
    created_at: str


class HitlDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    note: str = Field(default="", max_length=500)


class OutageToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class AuditEntry(BaseModel):
    ts: float
    request_id: str
    user: str
    layer: str
    decision: str
    details: dict[str, Any]


class Health(BaseModel):
    status: Literal["ok", "degraded"]
    policy_engine: bool
    rag_backend: str
    llm: dict[str, Any]
    mcp_scan_ok: bool
    guardrails_mode: str
    auth_mode: str


class InventoryWarehouse(BaseModel):
    warehouse_id: str
    city: str
    qty_on_hand: int


class InventorySubstitute(BaseModel):
    sku: str
    name: str
    price: float
    warehouses: list[InventoryWarehouse]


class InventoryView(BaseModel):
    found: bool
    sku: str | None = None
    name: str | None = None
    price: float | None = None
    total_in_stock: int = 0
    warehouses_with_stock: list[InventoryWarehouse] = []
    substitutes: list[InventorySubstitute] = []

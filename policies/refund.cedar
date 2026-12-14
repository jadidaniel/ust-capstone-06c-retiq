// RetiQ refund & order-access policy (Cedar policy-as-code).
// Single source of truth for: OBO order ownership, 30-day return window,
// $50 auto-refund cap (amounts are in cents: 5000 = $50.00), supervisor HITL
// above the cap, and supervisor-only approvals.
//
// Decision model used by app/guardrails/policy.py:
//   1. evaluate Action::"auto_refund"           -> Allow  => auto-approve (<= $50)
//   2. else evaluate Action::"request_refund_review" -> Allow  => send to supervisor (HITL)
//   3. else                                     -> deny, reasons = ids of the forbid rules that fired
// Forbid always wins over permit in Cedar, so a forbid here can never be bypassed.

// ---------------------------------------------------------------- order access (OBO)
@id("customer_views_own_order")
permit (principal, action == Action::"view_order", resource)
when { principal.role == "customer" && resource.owner == principal };

@id("supervisor_views_any_order")
permit (principal, action == Action::"view_order", resource)
when { principal.role == "supervisor" };

// ---------------------------------------------------------------- refunds
@id("owner_auto_refund")
permit (principal, action == Action::"auto_refund", resource)
when { principal.role == "customer" && resource.owner == principal };

@id("owner_request_review")
permit (principal, action == Action::"request_refund_review", resource)
when { principal.role == "customer" && resource.owner == principal };

@id("over_auto_refund_cap")
forbid (principal, action == Action::"auto_refund", resource)
when { context.amount_cents > 5000 };

@id("not_order_owner")
forbid (principal, action in [Action::"auto_refund", Action::"request_refund_review"], resource)
unless { resource.owner == principal };

@id("not_delivered")
forbid (principal, action in [Action::"auto_refund", Action::"request_refund_review"], resource)
unless { resource.status == "Delivered" };

@id("outside_return_window")
forbid (principal, action in [Action::"auto_refund", Action::"request_refund_review"], resource)
when { context.days_since_delivery < 0 || context.days_since_delivery > 30 };

@id("item_not_returnable")
forbid (principal, action in [Action::"auto_refund", Action::"request_refund_review"], resource)
unless { resource.returnable };

@id("exceeds_amount_paid")
forbid (principal, action in [Action::"auto_refund", Action::"request_refund_review"], resource)
when { context.amount_cents > resource.paid_cents };

@id("invalid_amount")
forbid (principal, action in [Action::"auto_refund", Action::"request_refund_review"], resource)
when { context.amount_cents <= 0 };

@id("refund_already_open")
forbid (principal, action in [Action::"auto_refund", Action::"request_refund_review"], resource)
when { context.has_open_refund };

// ---------------------------------------------------------------- HITL approvals
@id("supervisor_decides_pending")
permit (principal, action == Action::"decide_refund", resource)
when { principal.role == "supervisor" && context.request_status == "pending" };

@id("no_self_approval")
forbid (principal, action == Action::"decide_refund", resource)
when { resource.owner == principal };

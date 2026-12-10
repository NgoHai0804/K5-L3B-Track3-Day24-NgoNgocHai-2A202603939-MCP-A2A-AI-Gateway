from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Any

from .resilience import ResilientGateway
from .trace import TraceWriter

# Business metadata per primary_issue: cause code, responsible party, action, status, confidence.
_ISSUE_META: dict[str, dict[str, Any]] = {
    "canceled_order_paid": {
        "cause": "CANCELED_ORDER_PAID", "party": ("platform", None),
        "actions": ["REFUND_CUSTOMER"], "status": "action_required", "confidence": 0.9,
        "policy": "refund",
    },
    "unavailable_order_paid": {
        "cause": "UNAVAILABLE_ORDER_PAID", "party": ("seller", None),
        "actions": ["REFUND_CUSTOMER"], "status": "action_required", "confidence": 0.9,
        "policy": "refund",
    },
    "late_delivery_seller": {
        "cause": "LATE_DELIVERY_SELLER", "party": ("seller", None),
        "actions": ["REFUND_FREIGHT"], "status": "action_required", "confidence": 0.85,
        "policy": "late_delivery",
    },
    "late_delivery_logistics": {
        "cause": "LATE_DELIVERY_LOGISTICS", "party": ("logistics_provider", None),
        "actions": ["REFUND_FREIGHT"], "status": "action_required", "confidence": 0.85,
        "policy": "late_delivery",
    },
    "duplicate_charge": {
        "cause": "DUPLICATE_CAPTURE", "party": ("payment_provider", None),
        "actions": ["REFUND_DUPLICATE_CAPTURE"], "status": "action_required", "confidence": 0.95,
        "policy": "payments",
    },
    "payment_mismatch": {
        "cause": "PAYMENT_MISMATCH", "party": ("platform", None),
        "actions": ["REFUND_OVERCHARGE"], "status": "action_required", "confidence": 0.95,
        "policy": "payments",
    },
    "valid_split_payment": {
        "cause": "VALID_SPLIT_PAYMENT", "party": ("unknown", None),
        "actions": ["NO_ACTION"], "status": "no_action", "confidence": 0.95, "policy": "payments",
    },
    "refund_pending": {
        "cause": "REFUND_PENDING", "party": ("platform", None),
        "actions": ["INFORM_CUSTOMER_EXPECTED_DATE"], "status": "no_action", "confidence": 0.85,
        "policy": "refund_sla",
    },
    "refund_failed": {
        "cause": "REFUND_FAILED", "party": ("payment_provider", None),
        "actions": ["REISSUE_REFUND"], "status": "action_required", "confidence": 0.9,
        "policy": "refund_sla",
    },
    "unsupported_claim": {
        "cause": "UNSUPPORTED_CLAIM", "party": ("customer", None),
        "actions": ["NO_ACTION"], "status": "no_action", "confidence": 0.8,
        "policy": "late_delivery",
    },
    "insufficient_evidence": {
        "cause": "INSUFFICIENT_EVIDENCE", "party": ("unknown", None),
        "actions": ["ESCALATE_TO_MANUAL_REVIEW"], "status": "needs_investigation",
        "confidence": 0.2, "policy": None,
    },
}

_REFUND_REASON = {
    "canceled_order_paid": "CANCELED_ORDER_PAID",
    "unavailable_order_paid": "UNAVAILABLE_ORDER_PAID",
    "late_delivery_seller": "LATE_DELIVERY_FREIGHT",
    "late_delivery_logistics": "LATE_DELIVERY_FREIGHT",
    "duplicate_charge": "DUPLICATE_CAPTURE",
    "payment_mismatch": "PAYMENT_OVERCHARGE",
    "refund_failed": "FAILED_REFUND_REISSUE",
}


def _money(value: float) -> float:
    return float(round(float(value) + 1e-9, 2))


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _day(value: Any) -> date | None:
    parsed = _parse_dt(value)
    return parsed.date() if parsed else None


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    cid = case["case_id"]
    order_id = case["referenced_order_ids"][0] if case.get("referenced_order_ids") else None

    refs: list[str] = []

    def assign(agent: str, code: str) -> None:
        trace.emit(case_id=cid, event_type="task_assigned", actor="coordinator",
                   target=agent, decision_code=code)

    def consumed(agent: str, tool: str, evidence: dict[str, Any]) -> None:
        reference = evidence["evidence_ref"]
        if reference not in refs:
            refs.append(reference)
        trace.emit(case_id=cid, event_type="tool_result_consumed", actor=agent,
                   tool_name=tool, evidence_refs=[reference])

    def handoff(agent: str, code: str) -> None:
        trace.emit(case_id=cid, event_type="handoff", actor=agent,
                   target="coordinator", decision_code=code)

    def decided(agent: str, code: str, evidence: dict[str, Any]) -> None:
        trace.emit(case_id=cid, event_type="policy_decided", actor=agent,
                   decision_code=code, evidence_refs=[evidence["evidence_ref"]])

    async def call(agent: str, tool: str, **kwargs: str) -> dict[str, Any]:
        evidence = await gateway.call(tool, case_id=cid, **kwargs)
        consumed(agent, tool, evidence)
        return evidence["data"]

    def emit_output(issue: str, *, refund_brl: float, refund_lines: list[dict[str, Any]],
                    entities: dict[str, list[str]], conflict: list[dict[str, Any]],
                    seller_id: str | None = None) -> dict[str, Any]:
        meta = _ISSUE_META[issue]
        party_type, party_id = meta["party"]
        if issue == "late_delivery_seller" and seller_id:
            party_id = seller_id
        status = meta["status"]
        if status == "action_required" and refund_brl <= 0:
            status = "no_action"
        output = {
            "schema_version": "day24-l3a-output-v2",
            "case_id": cid,
            "assessment": {
                "primary_issue": issue,
                "case_status": status,
                "confidence": meta["confidence"],
            },
            "affected_entities": {
                "order_ids": [order_id] if order_id else [],
                "item_ids": entities.get("item_ids", [])[:20],
                "seller_ids": entities.get("seller_ids", [])[:20],
                "payment_references": entities.get("payment_references", [])[:20],
                "shipment_ids": entities.get("shipment_ids", [])[:20],
            },
            "root_cause_analysis": {
                "ranked_causes": [{"cause_code": meta["cause"], "rank": 1}],
                "responsible_parties": [{"party_type": party_type, "party_id": party_id}],
            },
            "evidence_refs": refs[:30],
            "data_conflicts": conflict,
            "financial_resolution": {
                "currency": "BRL",
                "recommended_refund_brl": _money(refund_brl),
                "refund_lines": refund_lines,
            },
            "resolution_actions": meta["actions"],
        }
        verify_and_finalize(output, trace, cid, refs)
        return output

    # --- Order agent -----------------------------------------------------------------
    assign("order-agent", "LOOKUP_ORDER")
    if not order_id:
        handoff("order-agent", "ORDER_MISSING")
        return emit_output("insufficient_evidence", refund_brl=0.0, refund_lines=[],
                           entities={}, conflict=[])
    order = await call("order-agent", "get_order", order_id=order_id)
    if not order.get("found", True):
        handoff("order-agent", "ORDER_NOT_FOUND")
        return emit_output("insufficient_evidence", refund_brl=0.0, refund_lines=[],
                           entities={}, conflict=[])
    status = order.get("order_status")
    handoff("order-agent", "ORDER_FOUND")

    if status in ("canceled", "unavailable"):
        return await _solve_paid_but_not_fulfilled(
            cid, order_id, status, call, assign, consumed, handoff, decided,
            emit_output, trace, refs)

    return await _solve_delivered(
        cid, order_id, order, call, assign, consumed, handoff, decided,
        emit_output, trace, refs)


async def _solve_paid_but_not_fulfilled(cid, order_id, status, call, assign, consumed,
                                        handoff, decided, emit_output, trace, refs):
    assign("payment-agent", "CHECK_PAYMENTS")
    payments = (await call("payment-agent", "get_payments", order_id=order_id)).get("payments", [])
    handoff("payment-agent", "PAYMENTS_CHECKED")
    pay_sum = _money(sum(_money(p["payment_value"]) for p in payments))

    assign("refund-agent", "CHECK_REFUNDS")
    refunds = (await call("refund-agent", "get_refunds", order_id=order_id)).get("refunds", [])
    handoff("refund-agent", "REFUNDS_CHECKED")

    entities = {
        "payment_references": [p["payment_reference"] for p in payments],
    }
    conflict: list[dict[str, Any]] = []

    if refunds:
        assign("policy-agent", "POLICY_REFUND_SLA")
        await call("policy-agent", "get_policy", topic="refund_sla")
        decided("policy-agent", "REFUND_SLA_APPLIED", {"evidence_ref": refs[-1]})
        failed = [r for r in refunds if r.get("status") == "failed"]
        if failed:
            amount = _money(sum(_money(r["amount"]) for r in failed))
            lines = [{"reason_code": "FAILED_REFUND_REISSUE", "amount_brl": amount,
                      "entity_id": order_id}]
            return emit_output("refund_failed", refund_brl=amount, refund_lines=lines,
                               entities=entities, conflict=conflict)
        # pending / in-progress: no new refund, just inform the customer.
        return emit_output("refund_pending", refund_brl=0.0, refund_lines=[],
                           entities=entities, conflict=conflict)

    assign("policy-agent", "POLICY_REFUND")
    await call("policy-agent", "get_policy", topic="refund")
    decided("policy-agent", "REFUND_FULL_CAPTURE", {"evidence_ref": refs[-1]})
    issue = "canceled_order_paid" if status == "canceled" else "unavailable_order_paid"
    amount = pay_sum
    lines = [{"reason_code": _REFUND_REASON[issue], "amount_brl": amount, "entity_id": order_id}]
    return emit_output(issue, refund_brl=amount, refund_lines=lines,
                       entities=entities, conflict=conflict)


async def _solve_delivered(cid, order_id, order, call, assign, consumed, handoff, decided,
                           emit_output, trace, refs):
    assign("order-agent", "LOOKUP_ITEMS")
    items = (await call("order-agent", "get_order_items", order_id=order_id)).get("items", [])
    handoff("order-agent", "ITEMS_FOUND")
    item_ids = [i["item_id"] for i in items]
    seller_ids = list(dict.fromkeys(i["seller_id"] for i in items))
    freight = _money(sum(_money(i["freight_value"]) for i in items))

    assign("shipment-agent", "CHECK_SHIPMENT")
    shipment = await call("shipment-agent", "get_shipment", order_id=order_id)
    handoff("shipment-agent", "SHIPMENT_CHECKED")

    delivered = shipment.get("delivered_at") or order.get("order_delivered_customer_date")
    estimated = (shipment.get("estimated_delivery_date")
                 or order.get("order_estimated_delivery_date"))
    delivered_day, estimated_day = _day(delivered), _day(estimated)
    late = bool(delivered_day and estimated_day and delivered_day > estimated_day)

    conflict: list[dict[str, Any]] = []
    order_delivered = order.get("order_delivered_customer_date")
    shipment_delivered = shipment.get("delivered_at")
    if order_delivered and shipment_delivered and order_delivered != shipment_delivered:
        conflict.append({
            "field": "delivered_at",
            "sources": ["order", "shipment"],
            "selected_source": "shipment",
            "resolution_code": "CARRIER_AUTHORITATIVE",
        })

    entities = {
        "item_ids": item_ids,
        "seller_ids": seller_ids,
        "shipment_ids": [shipment["shipment_id"]] if shipment.get("shipment_id") else [],
    }

    if late:
        assign("policy-agent", "POLICY_LATE_DELIVERY")
        await call("policy-agent", "get_policy", topic="late_delivery")
        decided("policy-agent", "LATE_DELIVERY_FREIGHT_REFUND", {"evidence_ref": refs[-1]})
        handed = _parse_dt(shipment.get("handed_to_carrier_at"))
        limit_dt = max((_parse_dt(i.get("shipping_limit_date")) for i in items
                        if _parse_dt(i.get("shipping_limit_date"))), default=None)
        seller_wins = bool(handed and limit_dt and handed > limit_dt)
        seller_id = None
        if seller_wins and items:
            latest = max(
                items,
                key=lambda i: _parse_dt(i.get("shipping_limit_date")) or datetime.min,
            )
            seller_id = latest["seller_id"]
            assign("order-agent", "LOOKUP_SELLER")
            await call("order-agent", "get_seller", seller_id=seller_id)
            handoff("order-agent", "SELLER_FOUND")
        issue = "late_delivery_seller" if seller_wins else "late_delivery_logistics"
        lines = [{"reason_code": _REFUND_REASON[issue], "amount_brl": freight,
                  "entity_id": order_id}]
        return emit_output(issue, refund_brl=freight, refund_lines=lines,
                           entities=entities, conflict=conflict, seller_id=seller_id)

    # Not late: the complaint must be about the money.
    assign("payment-agent", "CHECK_PAYMENTS")
    payments = (await call("payment-agent", "get_payments", order_id=order_id)).get("payments", [])
    handoff("payment-agent", "PAYMENTS_CHECKED")
    entities["payment_references"] = [p["payment_reference"] for p in payments]
    pay_sum = _money(sum(_money(p["payment_value"]) for p in payments))
    total = _money(sum(_money(i["price"]) for i in items) + freight)

    groups: dict[tuple[str, float], list[dict[str, Any]]] = defaultdict(list)
    for payment in payments:
        key = (payment.get("authorization_id", ""), _money(payment["payment_value"]))
        groups[key].append(payment)
    dups = [group for group in groups.values() if len(group) > 1]

    if dups:
        assign("policy-agent", "POLICY_PAYMENTS")
        await call("policy-agent", "get_policy", topic="payments")
        decided("policy-agent", "DUPLICATE_CAPTURE_REFUND", {"evidence_ref": refs[-1]})
        duplicate_amount = _money(sum(_money(g[0]["payment_value"]) * (len(g) - 1) for g in dups))
        duplicate_refs = [p["payment_reference"] for g in dups for p in g[1:]]
        entities["payment_references"] = duplicate_refs
        entity_id = duplicate_refs[0] if duplicate_refs else order_id
        lines = [{"reason_code": "DUPLICATE_CAPTURE", "amount_brl": duplicate_amount,
                  "entity_id": entity_id}]
        return emit_output("duplicate_charge", refund_brl=duplicate_amount, refund_lines=lines,
                           entities=entities, conflict=conflict)

    if pay_sum > _money(total + 0.01):
        assign("policy-agent", "POLICY_PAYMENTS")
        await call("policy-agent", "get_policy", topic="payments")
        decided("policy-agent", "OVERCHARGE_REFUND", {"evidence_ref": refs[-1]})
        over = _money(pay_sum - total)
        lines = [{"reason_code": "PAYMENT_OVERCHARGE", "amount_brl": over, "entity_id": order_id}]
        return emit_output("payment_mismatch", refund_brl=over, refund_lines=lines,
                           entities=entities, conflict=conflict)

    if len(payments) > 1 and abs(pay_sum - total) <= 0.01:
        assign("policy-agent", "POLICY_PAYMENTS")
        await call("policy-agent", "get_policy", topic="payments")
        decided("policy-agent", "SPLIT_PAYMENT_VALID", {"evidence_ref": refs[-1]})
        return emit_output("valid_split_payment", refund_brl=0.0, refund_lines=[],
                           entities=entities, conflict=conflict)

    # Evidence contradicts the complaint: the order arrived on time and the money matches.
    assign("policy-agent", "POLICY_LATE_DELIVERY")
    await call("policy-agent", "get_policy", topic="late_delivery")
    decided("policy-agent", "CLAIM_UNSUPPORTED", {"evidence_ref": refs[-1]})
    return emit_output("unsupported_claim", refund_brl=0.0, refund_lines=[],
                       entities=entities, conflict=conflict)


def verify_and_finalize(output: dict[str, Any], trace: TraceWriter, cid: str,
                        refs: list[str]) -> None:
    """Cross-check the draft before finalizing; downgrade instead of forcing a pass."""
    lines = output["financial_resolution"]["refund_lines"]
    total = _money(sum(_money(line["amount_brl"]) for line in lines))
    cited = output["evidence_refs"]
    received = set(refs)
    problem: str | None = None
    if any(ref not in received for ref in cited):
        problem = "EVIDENCE_NOT_RECEIVED"
    elif _money(output["financial_resolution"]["recommended_refund_brl"]) != total:
        problem = "REFUND_TOTAL_MISMATCH"
    elif output["assessment"]["case_status"] == "no_action" and total > 0:
        problem = "NO_ACTION_WITH_REFUND"
    elif (output["assessment"]["case_status"] == "action_required"
          and not output["resolution_actions"]):
        problem = "ACTION_REQUIRED_WITHOUT_ACTION"

    if problem:
        # Downgrade: never keep a conclusion the evidence does not hold up.
        meta = _ISSUE_META["insufficient_evidence"]
        output["assessment"] = {"primary_issue": "insufficient_evidence",
                                "case_status": "needs_investigation",
                                "confidence": meta["confidence"]}
        output["financial_resolution"] = {"currency": "BRL", "recommended_refund_brl": 0.0,
                                          "refund_lines": []}
        output["root_cause_analysis"] = {
            "ranked_causes": [{"cause_code": "VERIFIER_DOWNGRADE", "rank": 1}],
            "responsible_parties": [{"party_type": "unknown", "party_id": None}],
        }
        output["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
        code = f"DOWNGRADE_{problem}"
    else:
        output["financial_resolution"]["recommended_refund_brl"] = total
        code = "PASS"
    trace.emit(case_id=cid, event_type="verification_completed", actor="verifier",
               decision_code=code, evidence_refs=cited[:20] or None)

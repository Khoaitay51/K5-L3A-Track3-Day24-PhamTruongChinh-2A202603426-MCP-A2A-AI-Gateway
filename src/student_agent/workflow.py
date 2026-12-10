"""Multi-agent coordinator and specialist agents for Day 24 L3A complaint investigation."""

from __future__ import annotations

from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

_PAYMENT_KEYWORDS = (
    "charge",
    "payment",
    "twice",
    "double",
    "statement",
    "more than",
    "does not match",
    "amount",
    "price",
    "extra",
    "card",
)


def _assign(trace: TraceWriter, case_id: str, target: str, decision_code: str) -> None:
    trace.emit(
        case_id=case_id,
        event_type="task_assigned",
        actor="coordinator",
        target=target,
        decision_code=decision_code,
    )


def _consumed(
    trace: TraceWriter, case_id: str, actor: str, tool_name: str, evidence: dict[str, Any]
) -> None:
    trace.emit(
        case_id=case_id,
        event_type="tool_result_consumed",
        actor=actor,
        tool_name=tool_name,
        evidence_refs=[evidence["evidence_ref"]],
    )


def _handoff(
    trace: TraceWriter,
    case_id: str,
    actor: str,
    decision_code: str,
    evidence_refs: list[str] | None = None,
) -> None:
    refs = list(dict.fromkeys(evidence_refs))[:20] if evidence_refs else None
    trace.emit(
        case_id=case_id,
        event_type="handoff",
        actor=actor,
        target="coordinator",
        decision_code=decision_code,
        evidence_refs=refs,
    )


def _policy_decided(
    trace: TraceWriter, case_id: str, decision_code: str, evidence_ref: str
) -> None:
    trace.emit(
        case_id=case_id,
        event_type="policy_decided",
        actor="policy-agent",
        decision_code=decision_code,
        evidence_refs=[evidence_ref],
    )


def _is_payment_complaint(message: str) -> bool:
    lowered = message.lower()
    return any(keyword in lowered for keyword in _PAYMENT_KEYWORDS)


async def _run_order_agent(
    case_id: str, order_id: str, gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Fetch order record, items, and seller (when unavailable and items exist)."""
    order_ev = await gateway.call("get_order", case_id=case_id, order_id=order_id)
    _consumed(trace, case_id, "order-agent", "get_order", order_ev)
    order_data = order_ev["data"]
    refs = [order_ev["evidence_ref"]]

    if order_data.get("found") is False:
        _handoff(trace, case_id, "order-agent", "ORDER_NOT_FOUND", refs)
        return {
            "found": False,
            "order": order_data,
            "items": [],
            "item_ids": [],
            "seller_ids": [],
            "items_price_total": 0.0,
            "freight_total": 0.0,
            "expected_total": 0.0,
            "evidence_refs": refs,
        }

    items_ev = await gateway.call("get_order_items", case_id=case_id, order_id=order_id)
    _consumed(trace, case_id, "order-agent", "get_order_items", items_ev)
    refs.append(items_ev["evidence_ref"])

    items = items_ev["data"].get("items", [])
    item_ids = [item["item_id"] for item in items if item.get("item_id")]
    seller_ids = list(dict.fromkeys(item["seller_id"] for item in items if item.get("seller_id")))
    items_price_total = round(sum(float(item.get("price", 0.0)) for item in items), 2)
    freight_total = round(sum(float(item.get("freight_value", 0.0)) for item in items), 2)
    expected_total = round(items_price_total + freight_total, 2)

    if order_data.get("order_status") == "unavailable" and seller_ids:
        seller_ev = await gateway.call("get_seller", case_id=case_id, seller_id=seller_ids[0])
        _consumed(trace, case_id, "order-agent", "get_seller", seller_ev)
        refs.append(seller_ev["evidence_ref"])

    _handoff(trace, case_id, "order-agent", "ORDER_FOUND", refs)
    return {
        "found": True,
        "order": order_data,
        "items": items,
        "item_ids": item_ids,
        "seller_ids": seller_ids,
        "items_price_total": items_price_total,
        "freight_total": freight_total,
        "expected_total": expected_total,
        "evidence_refs": refs,
    }


async def _run_payment_agent(
    case_id: str,
    order_id: str,
    order_info: dict[str, Any],
    customer_message: str,
    gateway: ResilientGateway,
    trace: TraceWriter,
) -> dict[str, Any]:
    """Inspect payments and classify canceled/unavailable/duplicate/overcharge/split issues."""
    pay_ev = await gateway.call("get_payments", case_id=case_id, order_id=order_id)
    _consumed(trace, case_id, "payment-agent", "get_payments", pay_ev)
    pay_ref = pay_ev["evidence_ref"]
    pay_data = pay_ev["data"]

    payments = pay_data.get("payments", []) if pay_data.get("found", True) else []
    captured = [p for p in payments if p.get("status", "captured") == "captured"]
    captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)
    payment_refs = [p["payment_reference"] for p in captured if p.get("payment_reference")]

    order_status = order_info["order"].get("order_status")
    items = order_info["items"]
    seller_ids = order_info["seller_ids"]
    expected_total = order_info["expected_total"]

    result: dict[str, Any] = {
        "issue": None,
        "payment_refs": payment_refs,
        "evidence_refs": [pay_ref],
    }

    if order_status == "canceled" and captured_total > 0:
        result.update(
            {
                "issue": "canceled_order_paid",
                "case_status": "action_required",
                "confidence": 0.90,
                "cause_code": "CANCELED_ORDER_CHARGED",
                "responsible_parties": [{"party_type": "platform", "party_id": None}],
                "recommended_refund_brl": captured_total,
                "refund_lines": [
                    {
                        "reason_code": "CANCELED_ORDER_FULL_REFUND",
                        "amount_brl": captured_total,
                        "entity_id": order_id,
                    }
                ],
                "resolution_actions": ["ISSUE_FULL_REFUND", "NOTIFY_CUSTOMER"],
                "policy_topic": "refund",
            }
        )
        _handoff(trace, case_id, "payment-agent", "CANCELED_ORDER_PAID", [pay_ref])
        return result

    if order_status == "unavailable" and captured_total > 0:
        parties = (
            [{"party_type": "seller", "party_id": seller_ids[0]}]
            if seller_ids
            else [{"party_type": "platform", "party_id": None}]
        )
        result.update(
            {
                "issue": "unavailable_order_paid",
                "case_status": "action_required",
                "confidence": 0.90,
                "cause_code": "UNAVAILABLE_ORDER_CHARGED",
                "responsible_parties": parties,
                "recommended_refund_brl": captured_total,
                "refund_lines": [
                    {
                        "reason_code": "UNAVAILABLE_ORDER_FULL_REFUND",
                        "amount_brl": captured_total,
                        "entity_id": order_id,
                    }
                ],
                "resolution_actions": ["ISSUE_FULL_REFUND", "NOTIFY_CUSTOMER"],
                "policy_topic": "refund",
            }
        )
        _handoff(trace, case_id, "payment-agent", "UNAVAILABLE_ORDER_PAID", [pay_ref])
        return result

    seen_auth_amounts: set[tuple[str, float]] = set()
    duplicates: list[dict[str, Any]] = []
    for payment in captured:
        auth_id = payment.get("authorization_id")
        amount = round(float(payment.get("payment_value", 0.0)), 2)
        if not auth_id:
            continue
        key = (str(auth_id), amount)
        if key in seen_auth_amounts:
            duplicates.append(payment)
        else:
            seen_auth_amounts.add(key)

    if duplicates:
        refund_lines = [
            {
                "reason_code": "DUPLICATE_CAPTURE_REFUND",
                "amount_brl": round(float(dup.get("payment_value", 0.0)), 2),
                "entity_id": dup.get("payment_reference") or order_id,
            }
            for dup in duplicates
        ]
        refund_total = round(sum(line["amount_brl"] for line in refund_lines), 2)
        result.update(
            {
                "issue": "duplicate_charge",
                "case_status": "action_required",
                "confidence": 0.95,
                "cause_code": "DUPLICATE_PAYMENT_CAPTURE",
                "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
                "recommended_refund_brl": refund_total,
                "refund_lines": refund_lines,
                "resolution_actions": ["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"],
                "policy_topic": "payments",
            }
        )
        _handoff(trace, case_id, "payment-agent", "DUPLICATE_CHARGE", [pay_ref])
        return result

    if items and round(captured_total - expected_total, 2) > 0.01:
        overcharge = round(captured_total - expected_total, 2)
        entity_id = payment_refs[-1] if payment_refs else order_id
        result.update(
            {
                "issue": "payment_mismatch",
                "case_status": "action_required",
                "confidence": 0.93,
                "cause_code": "PAYMENT_OVERCHARGE",
                "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
                "recommended_refund_brl": overcharge,
                "refund_lines": [
                    {
                        "reason_code": "PAYMENT_OVERCHARGE_REFUND",
                        "amount_brl": overcharge,
                        "entity_id": entity_id,
                    }
                ],
                "resolution_actions": ["REFUND_OVERCHARGE", "NOTIFY_CUSTOMER"],
                "policy_topic": "payments",
            }
        )
        _handoff(trace, case_id, "payment-agent", "PAYMENT_MISMATCH", [pay_ref])
        return result

    if (
        len(captured) >= 2
        and items
        and abs(captured_total - expected_total) <= 0.02
        and _is_payment_complaint(customer_message)
    ):
        result.update(
            {
                "issue": "valid_split_payment",
                "case_status": "no_action",
                "confidence": 0.93,
                "cause_code": "VALID_SPLIT_PAYMENT",
                "responsible_parties": [{"party_type": "customer", "party_id": None}],
                "recommended_refund_brl": 0.0,
                "refund_lines": [],
                "resolution_actions": ["EXPLAIN_SPLIT_PAYMENT"],
                "policy_topic": "payments",
            }
        )
        _handoff(trace, case_id, "payment-agent", "VALID_SPLIT_PAYMENT", [pay_ref])
        return result

    _handoff(trace, case_id, "payment-agent", "PAYMENT_NO_ANOMALY", [pay_ref])
    return result


async def _run_policy_agent(
    case_id: str, topic: str, gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Fetch business policy for the identified issue domain."""
    topic_upper = topic.upper()
    _assign(trace, case_id, "policy-agent", f"FETCH_POLICY_{topic_upper}")
    pol_ev = await gateway.call("get_policy", case_id=case_id, topic=topic)
    _consumed(trace, case_id, "policy-agent", "get_policy", pol_ev)
    pol_ref = pol_ev["evidence_ref"]
    _policy_decided(trace, case_id, f"POLICY_{topic_upper}_APPLIED", pol_ref)
    _handoff(trace, case_id, "policy-agent", f"POLICY_{topic_upper}_READY", [pol_ref])
    return pol_ev


def _build_output(
    *,
    case_id: str,
    primary_issue: str,
    case_status: str,
    confidence: float,
    order_ids: list[str],
    item_ids: list[str],
    seller_ids: list[str],
    payment_references: list[str],
    shipment_ids: list[str],
    cause_code: str,
    responsible_parties: list[dict[str, Any]],
    evidence_refs: list[str],
    recommended_refund_brl: float,
    refund_lines: list[dict[str, Any]],
    resolution_actions: list[str],
) -> dict[str, Any]:
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": primary_issue,
            "case_status": case_status,
            "confidence": round(confidence, 4),
        },
        "affected_entities": {
            "order_ids": list(dict.fromkeys(order_ids))[:20],
            "item_ids": list(dict.fromkeys(item_ids))[:20],
            "seller_ids": list(dict.fromkeys(seller_ids))[:20],
            "payment_references": list(dict.fromkeys(payment_references))[:20],
            "shipment_ids": list(dict.fromkeys(shipment_ids))[:20],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": cause_code, "rank": 1}],
            "responsible_parties": responsible_parties,
        },
        "evidence_refs": list(dict.fromkeys(evidence_refs))[:30],
        "data_conflicts": [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": round(recommended_refund_brl, 2),
            "refund_lines": refund_lines,
        },
        "resolution_actions": list(dict.fromkeys(resolution_actions))[:8],
    }


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinate order-agent, payment-agent, and policy-agent for a customer complaint."""
    case_id = case["case_id"]
    referenced = case.get("referenced_order_ids") or []
    order_id = referenced[0] if referenced else None

    if order_id is None:
        return _build_output(
            case_id=case_id,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.2,
            order_ids=[],
            item_ids=[],
            seller_ids=[],
            payment_references=[],
            shipment_ids=[],
            cause_code="MISSING_ORDER_REFERENCE",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=[],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )

    _assign(trace, case_id, "order-agent", "LOOKUP_ORDER")
    order_info = await _run_order_agent(case_id, order_id, gateway, trace)

    if not order_info["found"]:
        return _build_output(
            case_id=case_id,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            order_ids=[],
            item_ids=[],
            seller_ids=[],
            payment_references=[],
            shipment_ids=[],
            cause_code="ORDER_NOT_FOUND",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=order_info["evidence_refs"],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )

    _assign(trace, case_id, "payment-agent", "ANALYZE_PAYMENTS")
    pay_info = await _run_payment_agent(
        case_id,
        order_id,
        order_info,
        case.get("customer_message", ""),
        gateway,
        trace,
    )

    all_refs = [*order_info["evidence_refs"], *pay_info["evidence_refs"]]
    if pay_info["issue"] is not None:
        pol_ev = await _run_policy_agent(case_id, pay_info["policy_topic"], gateway, trace)
        all_refs.append(pol_ev["evidence_ref"])
        return _build_output(
            case_id=case_id,
            primary_issue=pay_info["issue"],
            case_status=pay_info["case_status"],
            confidence=pay_info["confidence"],
            order_ids=[order_id],
            item_ids=order_info["item_ids"],
            seller_ids=order_info["seller_ids"],
            payment_references=pay_info["payment_refs"],
            shipment_ids=[],
            cause_code=pay_info["cause_code"],
            responsible_parties=pay_info["responsible_parties"],
            evidence_refs=all_refs,
            recommended_refund_brl=pay_info["recommended_refund_brl"],
            refund_lines=pay_info["refund_lines"],
            resolution_actions=pay_info["resolution_actions"],
        )

    return _build_output(
        case_id=case_id,
        primary_issue="insufficient_evidence",
        case_status="needs_investigation",
        confidence=0.3,
        order_ids=[order_id],
        item_ids=order_info["item_ids"],
        seller_ids=order_info["seller_ids"],
        payment_references=pay_info["payment_refs"],
        shipment_ids=[],
        cause_code="PENDING_SPECIALIST_INVESTIGATION",
        responsible_parties=[{"party_type": "unknown", "party_id": None}],
        evidence_refs=all_refs,
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
    )

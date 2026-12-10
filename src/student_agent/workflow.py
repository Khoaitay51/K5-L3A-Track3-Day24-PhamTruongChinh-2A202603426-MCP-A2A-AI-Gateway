"""Multi-agent workflow for Day 24 L3A complaint investigation with verifier."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

_EVIDENCE_REF_RE = re.compile(r"^ev_[A-Za-z0-9_-]{20,96}$")

_DELIVERY_KEYWORDS = (
    "late",
    "promised",
    "arrived",
    "never received",
    "package",
    "shipping",
    "delivery",
    "delivered",
)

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


def _parse_dt(value: str | None) -> datetime | None:
    """Parse ISO-8601 or space-separated timestamps into naive UTC-aligned datetimes."""
    if not value:
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


def _is_delivery_complaint(message: str) -> bool:
    lowered = message.lower()
    return any(keyword in lowered for keyword in _DELIVERY_KEYWORDS)


def _is_payment_complaint(message: str) -> bool:
    lowered = message.lower()
    return any(keyword in lowered for keyword in _PAYMENT_KEYWORDS)


@dataclass
class _CaseContext:
    """Per-case trace emitter and consumed-evidence tracker."""

    case_id: str
    trace: TraceWriter
    consumed_refs: set[str] = field(default_factory=set)
    known_refund_ids: set[str] = field(default_factory=set)

    def assign(self, target: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    def consumed(self, actor: str, tool_name: str, evidence: dict[str, Any]) -> str:
        ref = str(evidence["evidence_ref"])
        self.consumed_refs.add(ref)
        self.trace.emit(
            case_id=self.case_id,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[ref],
        )
        return ref

    def handoff(
        self, actor: str, decision_code: str, evidence_refs: list[str] | None = None
    ) -> None:
        refs = list(dict.fromkeys(evidence_refs))[:20] if evidence_refs else None
        self.trace.emit(
            case_id=self.case_id,
            event_type="handoff",
            actor=actor,
            target="coordinator",
            decision_code=decision_code,
            evidence_refs=refs,
        )

    def policy_decided(self, decision_code: str, evidence_ref: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code=decision_code,
            evidence_refs=[evidence_ref],
        )


async def _fetch_order(
    ctx: _CaseContext, order_id: str, gateway: ResilientGateway
) -> dict[str, Any]:
    """Order agent step 1: look up core order record."""
    ctx.assign("order-agent", "LOOKUP_ORDER")
    order_ev = await gateway.call("get_order", case_id=ctx.case_id, order_id=order_id)
    order_ref = ctx.consumed("order-agent", "get_order", order_ev)
    order_data = order_ev["data"]
    if order_data.get("found") is False:
        ctx.handoff("order-agent", "ORDER_NOT_FOUND", [order_ref])
        return {"found": False, "order": order_data, "ref": order_ref}
    ctx.handoff("order-agent", "ORDER_FOUND", [order_ref])
    return {"found": True, "order": order_data, "ref": order_ref}


async def _fetch_order_items(
    ctx: _CaseContext,
    order_id: str,
    gateway: ResilientGateway,
    *,
    fetch_seller_if_unavailable: bool = False,
) -> dict[str, Any]:
    """Order agent step 2: load items, totals, latest shipping_limit_date, optional seller."""
    ctx.assign("order-agent", "FETCH_ORDER_ITEMS")
    items_ev = await gateway.call("get_order_items", case_id=ctx.case_id, order_id=order_id)
    items_ref = ctx.consumed("order-agent", "get_order_items", items_ev)
    refs = [items_ref]

    items = items_ev["data"].get("items", [])
    item_ids = [item["item_id"] for item in items if item.get("item_id")]
    seller_ids = list(dict.fromkeys(item["seller_id"] for item in items if item.get("seller_id")))
    items_price_total = round(sum(float(item.get("price", 0.0)) for item in items), 2)
    freight_total = round(sum(float(item.get("freight_value", 0.0)) for item in items), 2)
    expected_total = round(items_price_total + freight_total, 2)

    limit_dts = [
        dt
        for item in items
        if (dt := _parse_dt(item.get("shipping_limit_date"))) is not None
    ]
    max_shipping_limit_dt = max(limit_dts) if limit_dts else None

    if fetch_seller_if_unavailable and seller_ids:
        seller_ev = await gateway.call(
            "get_seller", case_id=ctx.case_id, seller_id=seller_ids[0]
        )
        refs.append(ctx.consumed("order-agent", "get_seller", seller_ev))

    ctx.handoff("order-agent", "ORDER_ITEMS_LOADED", refs)
    return {
        "items": items,
        "item_ids": item_ids,
        "seller_ids": seller_ids,
        "items_price_total": items_price_total,
        "freight_total": freight_total,
        "expected_total": expected_total,
        "max_shipping_limit_dt": max_shipping_limit_dt,
        "refs": refs,
    }


async def _run_refund_agent(
    ctx: _CaseContext, order_id: str, received_at: str, gateway: ResilientGateway
) -> dict[str, Any]:
    """Refund agent: check refund status and SLA compliance."""
    ctx.assign("refund-agent", "CHECK_REFUNDS")
    ref_ev = await gateway.call("get_refunds", case_id=ctx.case_id, order_id=order_id)
    ref_ref = ctx.consumed("refund-agent", "get_refunds", ref_ev)
    ref_data = ref_ev["data"]
    refunds = ref_data.get("refunds", []) if ref_data.get("found", True) else []

    if not refunds:
        ctx.handoff("refund-agent", "NO_REFUND_RECORD", [ref_ref])
        return {"has_refund": False, "ref": ref_ref}

    primary = next(
        (r for r in refunds if r.get("status") == "failed"),
        next((r for r in refunds if r.get("status") == "pending"), refunds[0]),
    )
    refund_id = primary.get("refund_id")
    if refund_id:
        ctx.known_refund_ids.add(str(refund_id))
    payment_ref = primary.get("payment_reference")
    payment_refs = [str(payment_ref)] if payment_ref else []
    amount = round(float(primary.get("amount", 0.0)), 2)
    status = primary.get("status")

    if status == "failed":
        ctx.handoff("refund-agent", "REFUND_FAILED", [ref_ref])
        return {
            "has_refund": True,
            "ref": ref_ref,
            "issue": "refund_failed",
            "case_status": "action_required",
            "confidence": 0.95,
            "cause_code": "REFUND_PAYMENT_FAILED",
            "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
            "recommended_refund_brl": amount,
            "refund_lines": [
                {
                    "reason_code": "REISSUE_FAILED_REFUND",
                    "amount_brl": amount,
                    "entity_id": str(refund_id or order_id),
                }
            ],
            "resolution_actions": ["REISSUE_REFUND", "NOTIFY_CUSTOMER"],
            "payment_refs": payment_refs,
        }

    received_dt = _parse_dt(received_at)
    expected_dt = _parse_dt(primary.get("expected_by"))
    within_sla = (
        expected_dt is None
        or received_dt is None
        or received_dt <= expected_dt
    )
    if within_sla:
        ctx.handoff("refund-agent", "REFUND_PENDING_WITHIN_SLA", [ref_ref])
        return {
            "has_refund": True,
            "ref": ref_ref,
            "issue": "refund_pending",
            "case_status": "no_action",
            "confidence": 0.94,
            "cause_code": "REFUND_IN_PROGRESS_WITHIN_SLA",
            "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
            "recommended_refund_brl": 0.0,
            "refund_lines": [],
            "resolution_actions": ["INFORM_CUSTOMER_REFUND_SLA"],
            "payment_refs": payment_refs,
        }

    ctx.handoff("refund-agent", "REFUND_PENDING_OVERDUE", [ref_ref])
    return {
        "has_refund": True,
        "ref": ref_ref,
        "issue": "refund_pending",
        "case_status": "action_required",
        "confidence": 0.90,
        "cause_code": "REFUND_SLA_EXCEEDED",
        "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
        "recommended_refund_brl": amount,
        "refund_lines": [
            {
                "reason_code": "OVERDUE_REFUND_ESCALATION",
                "amount_brl": amount,
                "entity_id": str(refund_id or order_id),
            }
        ],
        "resolution_actions": ["ESCALATE_OVERDUE_REFUND", "NOTIFY_CUSTOMER"],
        "payment_refs": payment_refs,
    }


def _classify_payment(
    order_id: str,
    order_status: str | None,
    pay_data: dict[str, Any],
    items_info: dict[str, Any] | None,
    customer_message: str,
) -> dict[str, Any]:
    """Pure classification helper for payment anomalies once payment/item evidence is gathered."""
    payments = pay_data.get("payments", []) if pay_data.get("found", True) else []
    captured = [p for p in payments if p.get("status", "captured") == "captured"]
    captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)
    payment_refs = [p["payment_reference"] for p in captured if p.get("payment_reference")]

    if order_status == "canceled" and captured_total > 0:
        return {
            "issue": "canceled_order_paid",
            "decision_code": "CANCELED_ORDER_PAID",
            "case_status": "action_required",
            "confidence": 0.94,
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
            "payment_refs": payment_refs,
        }

    if order_status == "unavailable" and captured_total > 0:
        seller_ids = items_info["seller_ids"] if items_info else []
        parties = (
            [{"party_type": "seller", "party_id": seller_ids[0]}]
            if seller_ids
            else [{"party_type": "platform", "party_id": None}]
        )
        return {
            "issue": "unavailable_order_paid",
            "decision_code": "UNAVAILABLE_ORDER_PAID",
            "case_status": "action_required",
            "confidence": 0.94,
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
            "payment_refs": payment_refs,
        }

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
        return {
            "issue": "duplicate_charge",
            "decision_code": "DUPLICATE_CHARGE",
            "case_status": "action_required",
            "confidence": 0.95,
            "cause_code": "DUPLICATE_PAYMENT_CAPTURE",
            "responsible_parties": [{"party_type": "payment_provider", "party_id": None}],
            "recommended_refund_brl": refund_total,
            "refund_lines": refund_lines,
            "resolution_actions": ["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"],
            "policy_topic": "payments",
            "payment_refs": payment_refs,
        }

    if items_info and items_info["items"]:
        expected_total = items_info["expected_total"]
        if round(captured_total - expected_total, 2) > 0.01:
            overcharge = round(captured_total - expected_total, 2)
            entity_id = payment_refs[-1] if payment_refs else order_id
            return {
                "issue": "payment_mismatch",
                "decision_code": "PAYMENT_MISMATCH",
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
                "payment_refs": payment_refs,
            }

        if (
            len(captured) >= 2
            and abs(captured_total - expected_total) <= 0.02
            and _is_payment_complaint(customer_message)
        ):
            return {
                "issue": "valid_split_payment",
                "decision_code": "VALID_SPLIT_PAYMENT",
                "case_status": "no_action",
                "confidence": 0.93,
                "cause_code": "VALID_SPLIT_PAYMENT",
                "responsible_parties": [{"party_type": "customer", "party_id": None}],
                "recommended_refund_brl": 0.0,
                "refund_lines": [],
                "resolution_actions": ["EXPLAIN_SPLIT_PAYMENT"],
                "policy_topic": "payments",
                "payment_refs": payment_refs,
            }

    return {
        "issue": None,
        "decision_code": "PAYMENT_NO_ANOMALY",
        "payment_refs": payment_refs,
    }


async def _run_payment_agent(
    ctx: _CaseContext,
    order_id: str,
    order_status: str | None,
    items_info: dict[str, Any] | None,
    customer_message: str,
    gateway: ResilientGateway,
) -> dict[str, Any]:
    """Payment agent: fetch payment records and classify payment issues."""
    ctx.assign("payment-agent", "ANALYZE_PAYMENTS")
    pay_ev = await gateway.call("get_payments", case_id=ctx.case_id, order_id=order_id)
    pay_ref = ctx.consumed("payment-agent", "get_payments", pay_ev)
    pay_data = pay_ev["data"]

    classified = _classify_payment(order_id, order_status, pay_data, items_info, customer_message)
    ctx.handoff("payment-agent", classified["decision_code"], [pay_ref])
    classified["ref"] = pay_ref
    classified["pay_data"] = pay_data
    return classified


async def _run_shipment_agent(
    ctx: _CaseContext, order_id: str, order_data: dict[str, Any], gateway: ResilientGateway
) -> dict[str, Any]:
    """Shipment agent: evaluate delivery timing and detect source conflicts."""
    ctx.assign("shipment-agent", "CHECK_SHIPMENT")
    shp_ev = await gateway.call("get_shipment", case_id=ctx.case_id, order_id=order_id)
    shp_ref = ctx.consumed("shipment-agent", "get_shipment", shp_ev)
    shp_data = shp_ev["data"]

    if shp_data.get("found") is False:
        ctx.handoff("shipment-agent", "SHIPMENT_NOT_FOUND", [shp_ref])
        return {"found": False, "ref": shp_ref}

    order_deliv = order_data.get("order_delivered_customer_date")
    shp_deliv = shp_data.get("delivered_at")
    has_conflict = bool(order_deliv and shp_deliv and order_deliv != shp_deliv)

    authoritative_deliv = shp_deliv or order_deliv
    delivered_dt = _parse_dt(authoritative_deliv)
    estimated_dt = _parse_dt(
        shp_data.get("estimated_delivery_date") or order_data.get("order_estimated_delivery_date")
    )
    is_late = (
        delivered_dt is not None
        and estimated_dt is not None
        and delivered_dt.date() > estimated_dt.date()
    )

    decision = "DELIVERY_LATE" if is_late else "DELIVERY_ON_TIME"
    if has_conflict:
        decision += "_SOURCE_CONFLICT"
    ctx.handoff("shipment-agent", decision, [shp_ref])

    return {
        "found": True,
        "ref": shp_ref,
        "shipment": shp_data,
        "shipment_id": shp_data.get("shipment_id"),
        "has_conflict": has_conflict,
        "is_late": is_late,
    }


async def _run_policy_agent(
    ctx: _CaseContext, topic: str, gateway: ResilientGateway
) -> str:
    """Policy agent: fetch policy for a domain topic and record policy_decided."""
    topic_upper = topic.upper()
    ctx.assign("policy-agent", f"FETCH_POLICY_{topic_upper}")
    pol_ev = await gateway.call("get_policy", case_id=ctx.case_id, topic=topic)
    pol_ref = ctx.consumed("policy-agent", "get_policy", pol_ev)
    ctx.policy_decided(f"POLICY_{topic_upper}_APPLIED", pol_ref)
    ctx.handoff("policy-agent", f"POLICY_{topic_upper}_READY", [pol_ref])
    return pol_ref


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
    data_conflicts: list[dict[str, Any]],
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
        "data_conflicts": data_conflicts,
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": round(recommended_refund_brl, 2),
            "refund_lines": refund_lines,
        },
        "resolution_actions": list(dict.fromkeys(resolution_actions))[:8],
    }


def _run_verifier(ctx: _CaseContext, draft: dict[str, Any]) -> dict[str, Any]:
    """Verifier: check invariants on evidence, totals, entities, status, and confidence."""
    ctx.assign("verifier", "VERIFY_CONCLUSION")
    assessment = draft["assessment"]
    entities = draft["affected_entities"]
    fin = draft["financial_resolution"]
    actions = draft["resolution_actions"]
    parties = draft["root_cause_analysis"]["responsible_parties"]
    refs = draft["evidence_refs"]

    valid_refs = [
        ref for ref in refs if ref in ctx.consumed_refs and _EVIDENCE_REF_RE.fullmatch(ref)
    ]

    failure_reason: str | None = None
    if entities["order_ids"] and not valid_refs:
        failure_reason = "MISSING_EVIDENCE"
    elif len(valid_refs) != len(refs):
        failure_reason = "UNCONSUMED_EVIDENCE_REF"

    if failure_reason is None:
        rec_refund = float(fin["recommended_refund_brl"])
        lines = fin["refund_lines"]
        line_sum = round(sum(float(line["amount_brl"]) for line in lines), 2)
        if rec_refund < 0 or any(float(line["amount_brl"]) < 0 for line in lines):
            failure_reason = "NEGATIVE_REFUND"
        elif abs(line_sum - round(rec_refund, 2)) > 0.01:
            failure_reason = "REFUND_TOTAL_MISMATCH"

    if failure_reason is None:
        status = assessment["case_status"]
        rec_refund = float(fin["recommended_refund_brl"])
        conf = float(assessment["confidence"])
        if status == "no_action" and (rec_refund != 0.0 or fin["refund_lines"]):
            failure_reason = "NO_ACTION_WITH_REFUND"
        elif status == "action_required" and not actions:
            failure_reason = "ACTION_REQUIRED_NO_ACTIONS"
        elif assessment["primary_issue"] == "insufficient_evidence" and (
            status != "needs_investigation"
            or rec_refund != 0.0
            or fin["refund_lines"]
            or conf > 0.4
        ):
            failure_reason = "INVALID_INSUFFICIENT_EVIDENCE"
        elif not (0.0 <= conf <= 1.0):
            failure_reason = "CONFIDENCE_OUT_OF_BOUNDS"

    if failure_reason is None:
        allowed_entity_ids = (
            set(entities["order_ids"])
            | set(entities["payment_references"])
            | ctx.known_refund_ids
        )
        for line in fin["refund_lines"]:
            eid = line.get("entity_id")
            if eid is not None and eid not in allowed_entity_ids:
                failure_reason = "UNKNOWN_REFUND_ENTITY"
                break
        if failure_reason is None:
            seller_set = set(entities["seller_ids"])
            for party in parties:
                if party["party_type"] == "seller" and (
                    not party.get("party_id") or party["party_id"] not in seller_set
                ):
                    failure_reason = "SELLER_ENTITY_MISMATCH"
                    break

    if failure_reason is None:
        ctx.trace.emit(
            case_id=ctx.case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code="PASS",
            evidence_refs=valid_refs[:20],
            attributes={
                "passed": True,
                "conflicts": len(draft["data_conflicts"]),
            },
        )
        return draft

    downgraded = _build_output(
        case_id=ctx.case_id,
        primary_issue="insufficient_evidence",
        case_status="needs_investigation",
        confidence=0.25,
        order_ids=entities["order_ids"],
        item_ids=entities["item_ids"],
        seller_ids=entities["seller_ids"],
        payment_references=entities["payment_references"],
        shipment_ids=entities["shipment_ids"],
        cause_code=f"VERIFIER_{failure_reason}",
        responsible_parties=[{"party_type": "unknown", "party_id": None}],
        evidence_refs=valid_refs,
        data_conflicts=draft["data_conflicts"],
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
    )
    ctx.trace.emit(
        case_id=ctx.case_id,
        event_type="verification_completed",
        actor="verifier",
        decision_code=f"DOWNGRADED_{failure_reason}"[:80],
        evidence_refs=valid_refs[:20],
        attributes={"passed": False, "downgraded": True},
    )
    return downgraded


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinate order, payment, shipment, refund, policy agents and verifier."""
    case_id = case["case_id"]
    ctx = _CaseContext(case_id=case_id, trace=trace)
    referenced = case.get("referenced_order_ids") or []
    order_id = referenced[0] if referenced else None

    if order_id is None:
        draft = _build_output(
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
            data_conflicts=[],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return _run_verifier(ctx, draft)

    order_res = await _fetch_order(ctx, order_id, gateway)
    order_ref = order_res["ref"]
    if not order_res["found"]:
        draft = _build_output(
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
            evidence_refs=[order_ref],
            data_conflicts=[],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return _run_verifier(ctx, draft)

    order_data = order_res["order"]
    order_status = order_data.get("order_status")
    customer_message = case.get("customer_message", "")

    if order_status == "canceled":
        refund_res = await _run_refund_agent(
            ctx, order_id, case.get("received_at", ""), gateway
        )
        if refund_res["has_refund"]:
            pol_ref = await _run_policy_agent(ctx, "refund_sla", gateway)
            draft = _build_output(
                case_id=case_id,
                primary_issue=refund_res["issue"],
                case_status=refund_res["case_status"],
                confidence=refund_res["confidence"],
                order_ids=[order_id],
                item_ids=[],
                seller_ids=[],
                payment_references=refund_res["payment_refs"],
                shipment_ids=[],
                cause_code=refund_res["cause_code"],
                responsible_parties=refund_res["responsible_parties"],
                evidence_refs=[order_ref, refund_res["ref"], pol_ref],
                data_conflicts=[],
                recommended_refund_brl=refund_res["recommended_refund_brl"],
                refund_lines=refund_res["refund_lines"],
                resolution_actions=refund_res["resolution_actions"],
            )
            return _run_verifier(ctx, draft)

        pay_res = await _run_payment_agent(
            ctx, order_id, order_status, None, customer_message, gateway
        )
        if pay_res["issue"] is not None:
            pol_ref = await _run_policy_agent(ctx, pay_res["policy_topic"], gateway)
            draft = _build_output(
                case_id=case_id,
                primary_issue=pay_res["issue"],
                case_status=pay_res["case_status"],
                confidence=pay_res["confidence"],
                order_ids=[order_id],
                item_ids=[],
                seller_ids=[],
                payment_references=pay_res["payment_refs"],
                shipment_ids=[],
                cause_code=pay_res["cause_code"],
                responsible_parties=pay_res["responsible_parties"],
                evidence_refs=[order_ref, pay_res["ref"], pol_ref],
                data_conflicts=[],
                recommended_refund_brl=pay_res["recommended_refund_brl"],
                refund_lines=pay_res["refund_lines"],
                resolution_actions=pay_res["resolution_actions"],
            )
            return _run_verifier(ctx, draft)

    elif order_status == "unavailable":
        items_info = await _fetch_order_items(
            ctx, order_id, gateway, fetch_seller_if_unavailable=True
        )
        pay_res = await _run_payment_agent(
            ctx, order_id, order_status, items_info, customer_message, gateway
        )
        if pay_res["issue"] is not None:
            pol_ref = await _run_policy_agent(ctx, pay_res["policy_topic"], gateway)
            draft = _build_output(
                case_id=case_id,
                primary_issue=pay_res["issue"],
                case_status=pay_res["case_status"],
                confidence=pay_res["confidence"],
                order_ids=[order_id],
                item_ids=items_info["item_ids"],
                seller_ids=items_info["seller_ids"],
                payment_references=pay_res["payment_refs"],
                shipment_ids=[],
                cause_code=pay_res["cause_code"],
                responsible_parties=pay_res["responsible_parties"],
                evidence_refs=[order_ref, *items_info["refs"], pay_res["ref"], pol_ref],
                data_conflicts=[],
                recommended_refund_brl=pay_res["recommended_refund_brl"],
                refund_lines=pay_res["refund_lines"],
                resolution_actions=pay_res["resolution_actions"],
            )
            return _run_verifier(ctx, draft)

    elif _is_delivery_complaint(customer_message):
        shp_res = await _run_shipment_agent(ctx, order_id, order_data, gateway)
        if not shp_res["found"]:
            draft = _build_output(
                case_id=case_id,
                primary_issue="insufficient_evidence",
                case_status="needs_investigation",
                confidence=0.25,
                order_ids=[order_id],
                item_ids=[],
                seller_ids=[],
                payment_references=[],
                shipment_ids=[],
                cause_code="SHIPMENT_NOT_FOUND",
                responsible_parties=[{"party_type": "unknown", "party_id": None}],
                evidence_refs=[order_ref, shp_res["ref"]],
                data_conflicts=[],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
            )
            return _run_verifier(ctx, draft)

        data_conflicts: list[dict[str, Any]] = []
        extra_refs: list[str] = []
        if shp_res["has_conflict"]:
            ds_ref = await _run_policy_agent(ctx, "data_sources", gateway)
            extra_refs.append(ds_ref)
            data_conflicts.append(
                {
                    "field": "delivered_at",
                    "sources": ["order", "shipment"],
                    "selected_source": "shipment",
                    "resolution_code": "PREFER_CARRIER_TRACKING",
                }
            )

        pol_late_ref = await _run_policy_agent(ctx, "late_delivery", gateway)
        shipment_ids = [shp_res["shipment_id"]] if shp_res["shipment_id"] else []

        if not shp_res["is_late"]:
            draft = _build_output(
                case_id=case_id,
                primary_issue="unsupported_claim",
                case_status="no_action",
                confidence=0.94,
                order_ids=[order_id],
                item_ids=[],
                seller_ids=[],
                payment_references=[],
                shipment_ids=shipment_ids,
                cause_code="CLAIM_CONTRADICTED_BY_DELIVERY_EVIDENCE",
                responsible_parties=[{"party_type": "customer", "party_id": None}],
                evidence_refs=[order_ref, shp_res["ref"], pol_late_ref, *extra_refs],
                data_conflicts=data_conflicts,
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["SHARE_DELIVERY_PROOF", "CLOSE_NO_ACTION"],
            )
            return _run_verifier(ctx, draft)

        items_info = await _fetch_order_items(ctx, order_id, gateway)
        handed_dt = _parse_dt(shp_res["shipment"].get("handed_to_carrier_at"))
        max_limit_dt = items_info["max_shipping_limit_dt"]
        seller_ids = items_info["seller_ids"]

        if handed_dt is not None and max_limit_dt is not None and handed_dt > max_limit_dt:
            primary_issue = "late_delivery_seller"
            cause_code = "SELLER_LATE_HANDOFF"
            parties = (
                [{"party_type": "seller", "party_id": seller_ids[0]}]
                if seller_ids
                else [{"party_type": "unknown", "party_id": None}]
            )
        else:
            primary_issue = "late_delivery_logistics"
            cause_code = "CARRIER_TRANSIT_DELAY"
            carrier_id = shp_res["shipment"].get("carrier_id")
            parties = [{"party_type": "logistics_provider", "party_id": carrier_id}]

        freight_refund = items_info["freight_total"]
        draft = _build_output(
            case_id=case_id,
            primary_issue=primary_issue,
            case_status="action_required",
            confidence=0.90 if data_conflicts else 0.94,
            order_ids=[order_id],
            item_ids=items_info["item_ids"],
            seller_ids=seller_ids,
            payment_references=[],
            shipment_ids=shipment_ids,
            cause_code=cause_code,
            responsible_parties=parties,
            evidence_refs=[
                order_ref,
                *items_info["refs"],
                shp_res["ref"],
                pol_late_ref,
                *extra_refs,
            ],
            data_conflicts=data_conflicts,
            recommended_refund_brl=freight_refund,
            refund_lines=[
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                    "amount_brl": freight_refund,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["REFUND_SHIPPING_FEE", "NOTIFY_CUSTOMER"],
        )
        return _run_verifier(ctx, draft)

    else:
        pay_res = await _run_payment_agent(
            ctx, order_id, order_status, None, customer_message, gateway
        )
        if pay_res["issue"] == "duplicate_charge":
            pol_ref = await _run_policy_agent(ctx, pay_res["policy_topic"], gateway)
            draft = _build_output(
                case_id=case_id,
                primary_issue=pay_res["issue"],
                case_status=pay_res["case_status"],
                confidence=pay_res["confidence"],
                order_ids=[order_id],
                item_ids=[],
                seller_ids=[],
                payment_references=pay_res["payment_refs"],
                shipment_ids=[],
                cause_code=pay_res["cause_code"],
                responsible_parties=pay_res["responsible_parties"],
                evidence_refs=[order_ref, pay_res["ref"], pol_ref],
                data_conflicts=[],
                recommended_refund_brl=pay_res["recommended_refund_brl"],
                refund_lines=pay_res["refund_lines"],
                resolution_actions=pay_res["resolution_actions"],
            )
            return _run_verifier(ctx, draft)

        items_info = await _fetch_order_items(ctx, order_id, gateway)
        reclassified = _classify_payment(
            order_id, order_status, pay_res["pay_data"], items_info, customer_message
        )
        if reclassified["issue"] is not None:
            pol_ref = await _run_policy_agent(ctx, reclassified["policy_topic"], gateway)
            draft = _build_output(
                case_id=case_id,
                primary_issue=reclassified["issue"],
                case_status=reclassified["case_status"],
                confidence=reclassified["confidence"],
                order_ids=[order_id],
                item_ids=items_info["item_ids"],
                seller_ids=items_info["seller_ids"],
                payment_references=reclassified["payment_refs"],
                shipment_ids=[],
                cause_code=reclassified["cause_code"],
                responsible_parties=reclassified["responsible_parties"],
                evidence_refs=[order_ref, *items_info["refs"], pay_res["ref"], pol_ref],
                data_conflicts=[],
                recommended_refund_brl=reclassified["recommended_refund_brl"],
                refund_lines=reclassified["refund_lines"],
                resolution_actions=reclassified["resolution_actions"],
            )
            return _run_verifier(ctx, draft)

    fallback_draft = _build_output(
        case_id=case_id,
        primary_issue="insufficient_evidence",
        case_status="needs_investigation",
        confidence=0.25,
        order_ids=[order_id],
        item_ids=[],
        seller_ids=[],
        payment_references=[],
        shipment_ids=[],
        cause_code="INSUFFICIENT_CASE_EVIDENCE",
        responsible_parties=[{"party_type": "unknown", "party_id": None}],
        evidence_refs=[order_ref],
        data_conflicts=[],
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
    )
    return _run_verifier(ctx, fallback_draft)

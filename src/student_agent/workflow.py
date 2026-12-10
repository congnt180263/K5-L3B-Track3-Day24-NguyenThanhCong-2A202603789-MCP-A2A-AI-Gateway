from __future__ import annotations

from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

_TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d")


def _parse_dt(value: str | None) -> datetime | None:
    """Parse an Olist/ISO timestamp string into a naive UTC datetime."""
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1]
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _classify_complaint(message: str) -> str:
    """Deterministic keyword-based complaint intent classifier (fallback-safe)."""
    text = message.lower()
    if "haven't received my refund" in text or "where is the refund" in text:
        return "refund_status"
    if "out of stock" in text or "unavailable" in text:
        return "unavailable"
    if "canceled" in text or "cancelled" in text:
        return "canceled"
    if any(
        kw in text
        for kw in (
            "charged twice",
            "double charge",
            "same charge twice",
            "more than one charge",
            "several payments",
            "charged more",
            "does not match",
            "wrong with the payment",
        )
    ):
        return "payment"
    if any(kw in text for kw in ("late", "promised date", "never received", "never heard back")):
        return "delivery"
    return "unknown"


class _CaseContext:
    """Tracks evidence references and trace emissions for a single case."""

    def __init__(self, case_id: str, trace: TraceWriter) -> None:
        self.case_id = case_id
        self.trace = trace
        self.evidence_refs: list[str] = []

    def assign(self, target: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    def handoff(self, actor: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="handoff",
            actor=actor,
            target="coordinator",
            decision_code=decision_code,
        )

    def consume(self, actor: str, tool_name: str, evidence: dict[str, Any]) -> dict[str, Any]:
        ref = evidence["evidence_ref"]
        if ref not in self.evidence_refs:
            self.evidence_refs.append(ref)
        self.trace.emit(
            case_id=self.case_id,
            event_type="tool_result_consumed",
            actor=actor,
            tool_name=tool_name,
            evidence_refs=[ref],
        )
        return evidence

    def policy_decided(self, decision_code: str, ref: str) -> None:
        self.trace.emit(
            case_id=self.case_id,
            event_type="policy_decided",
            actor="policy-agent",
            decision_code=decision_code,
            evidence_refs=[ref],
        )


def _detect_duplicate_capture(payments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the duplicate capture payment dict if two captures share authorization_id & value."""
    seen: set[tuple[str, float]] = set()
    for pay in payments:
        if pay.get("status", "captured") != "captured":
            continue
        auth_id = pay.get("authorization_id")
        val = round(float(pay.get("payment_value", 0.0)), 2)
        if not auth_id:
            continue
        key = (str(auth_id), val)
        if key in seen:
            return pay
        seen.add(key)
    return None


def _verify_and_finalize(
    output: dict[str, Any], ctx: _CaseContext, allowed_refs: set[str]
) -> dict[str, Any]:
    """Verifier agent: enforce output invariants or downgrade to insufficient_evidence."""
    assessment = output["assessment"]
    fin = output["financial_resolution"]
    lines_total = round(sum(float(line["amount_brl"]) for line in fin["refund_lines"]), 2)
    rec_total = round(float(fin["recommended_refund_brl"]), 2)

    issues: list[str] = []
    if lines_total != rec_total:
        issues.append("REFUND_TOTAL_MISMATCH")
    if assessment["case_status"] == "no_action" and (rec_total > 0 or fin["refund_lines"]):
        issues.append("NO_ACTION_WITH_REFUND")
    if assessment["case_status"] == "action_required" and not output["resolution_actions"]:
        issues.append("ACTION_REQUIRED_WITHOUT_ACTIONS")
    if not (0.0 <= float(assessment["confidence"]) <= 1.0):
        issues.append("CONFIDENCE_OUT_OF_BOUNDS")
    if any(ref not in allowed_refs for ref in output["evidence_refs"]):
        issues.append("UNCONSUMED_OR_FOREIGN_REF")
    if assessment["primary_issue"] == "insufficient_evidence" and (
        rec_total > 0 or assessment["case_status"] != "needs_investigation"
    ):
        issues.append("INVALID_INSUFFICIENT_EVIDENCE")

    if issues:
        code = f"DOWNGRADED_{issues[0]}"[:80]
        output["assessment"] = {
            "primary_issue": "insufficient_evidence",
            "case_status": "needs_investigation",
            "confidence": 0.2,
        }
        output["financial_resolution"] = {
            "currency": "BRL",
            "recommended_refund_brl": 0.0,
            "refund_lines": [],
        }
        output["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
        ctx.trace.emit(
            case_id=ctx.case_id,
            event_type="verification_completed",
            actor="verifier",
            decision_code=code,
            evidence_refs=output["evidence_refs"][:20],
        )
        return output

    ctx.trace.emit(
        case_id=ctx.case_id,
        event_type="verification_completed",
        actor="verifier",
        decision_code="PASS",
        evidence_refs=output["evidence_refs"][:20],
    )
    return output


def _build_output(
    case_id: str,
    *,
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
            "responsible_parties": responsible_parties[:5],
        },
        "evidence_refs": list(dict.fromkeys(evidence_refs))[:30],
        "data_conflicts": data_conflicts[:5],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": round(recommended_refund_brl, 2),
            "refund_lines": refund_lines[:10],
        },
        "resolution_actions": list(dict.fromkeys(resolution_actions))[:8],
    }


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinator + specialist agents + verifier workflow for Day 24 L3A."""
    cid = case["case_id"]
    ctx = _CaseContext(cid, trace)
    order_ids = case.get("referenced_order_ids") or []
    order_id = order_ids[0] if order_ids else None
    intent = _classify_complaint(case.get("customer_message", ""))

    if not order_id:
        output = _build_output(
            cid,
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
        return _verify_and_finalize(output, ctx, set())

    # 1. Order Agent
    ctx.assign("order-agent", "LOOKUP_ORDER")
    order_ev = ctx.consume(
        "order-agent", "get_order", await gateway.call("get_order", case_id=cid, order_id=order_id)
    )
    order_data = order_ev["data"]
    if not order_data.get("found", True):
        ctx.handoff("order-agent", "ORDER_NOT_FOUND")
        output = _build_output(
            cid,
            primary_issue="insufficient_evidence",
            case_status="needs_investigation",
            confidence=0.25,
            order_ids=[order_id],
            item_ids=[],
            seller_ids=[],
            payment_references=[],
            shipment_ids=[],
            cause_code="ORDER_NOT_FOUND",
            responsible_parties=[{"party_type": "unknown", "party_id": None}],
            evidence_refs=ctx.evidence_refs,
            data_conflicts=[],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
        )
        return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

    items_ev = ctx.consume(
        "order-agent",
        "get_order_items",
        await gateway.call("get_order_items", case_id=cid, order_id=order_id),
    )
    items: list[dict[str, Any]] = items_ev["data"].get("items", [])
    item_ids = [str(i["item_id"]) for i in items if i.get("item_id")]
    seller_ids = [str(i["seller_id"]) for i in items if i.get("seller_id")]
    customer_id = order_data.get("customer_id")
    order_status = str(order_data.get("order_status", "")).lower()
    ctx.handoff("order-agent", "ORDER_FOUND")

    payments: list[dict[str, Any]] = []
    payment_refs: list[str] = []
    refunds: list[dict[str, Any]] = []
    shipment_data: dict[str, Any] = {}
    shipment_ids: list[str] = []
    data_conflicts: list[dict[str, Any]] = []

    # 2. Refund Agent (when refund complaint or canceled/unavailable order)
    if intent == "refund_status" or order_status in ("canceled", "unavailable"):
        ctx.assign("refund-agent", "CHECK_REFUNDS")
        refund_ev = ctx.consume(
            "refund-agent",
            "get_refunds",
            await gateway.call("get_refunds", case_id=cid, order_id=order_id),
        )
        refunds = refund_ev["data"].get("refunds", [])
        ctx.handoff("refund-agent", "REFUNDS_CHECKED" if refunds else "NO_REFUNDS_FOUND")

    # 3. Payment Agent (when payment/canceled/unavailable or no refund yet)
    payment_intents = ("payment", "canceled", "unavailable", "refund_status", "unknown")
    if intent in payment_intents or order_status in ("canceled", "unavailable"):
        ctx.assign("payment-agent", "CHECK_PAYMENTS")
        pay_ev = ctx.consume(
            "payment-agent",
            "get_payments",
            await gateway.call("get_payments", case_id=cid, order_id=order_id),
        )
        payments = pay_ev["data"].get("payments", [])
        payment_refs = [str(p["payment_reference"]) for p in payments if p.get("payment_reference")]
        ctx.handoff("payment-agent", "PAYMENTS_CHECKED")

    # 4. Shipment Agent (delivery complaint or non-canceled order with unknown intent)
    if intent == "delivery" or (
        order_status not in ("canceled", "unavailable") and intent == "unknown"
    ):
        ctx.assign("shipment-agent", "CHECK_SHIPMENT")
        ship_ev = ctx.consume(
            "shipment-agent",
            "get_shipment",
            await gateway.call("get_shipment", case_id=cid, order_id=order_id),
        )
        shipment_data = ship_ev["data"]
        if shipment_data.get("shipment_id"):
            shipment_ids.append(str(shipment_data["shipment_id"]))
        ctx.handoff(
            "shipment-agent",
            "SHIPMENT_FOUND" if shipment_data.get("found", True) else "SHIPMENT_NOT_FOUND",
        )

    # Check data conflicts between order and shipment delivered_at
    order_deliv = order_data.get("order_delivered_customer_date")
    ship_deliv = shipment_data.get("delivered_at") if shipment_data.get("found", True) else None
    if order_deliv and ship_deliv and order_deliv != ship_deliv:
        ctx.assign("policy-agent", "RESOLVE_DATA_CONFLICT")
        ds_ev = ctx.consume(
            "policy-agent",
            "get_policy",
            await gateway.call("get_policy", case_id=cid, topic="data_sources"),
        )
        ctx.policy_decided("DATA_SOURCE_SHIPMENT_AUTHORITATIVE", ds_ev["evidence_ref"])
        ctx.handoff("policy-agent", "DATA_CONFLICT_RESOLVED")
        data_conflicts.append(
            {
                "field": "delivered_at",
                "sources": ["order", "shipment"],
                "selected_source": "shipment",
                "resolution_code": "PREFER_CARRIER_TRACKING",
            }
        )
    authoritative_delivered_at = ship_deliv or order_deliv

    # 5. Policy-guided classification & financial resolution
    captured = [p for p in payments if p.get("status", "captured") == "captured"]
    captured_total = round(sum(float(p.get("payment_value", 0.0)) for p in captured), 2)
    expected_total = round(
        sum(float(i.get("price", 0.0)) + float(i.get("freight_value", 0.0)) for i in items), 2
    )
    freight_total = round(sum(float(i.get("freight_value", 0.0)) for i in items), 2)

    async def apply_policy(topic: str, code: str) -> None:
        ctx.assign("policy-agent", f"CHECK_POLICY_{topic.upper()}")
        pol_ev = ctx.consume(
            "policy-agent",
            "get_policy",
            await gateway.call("get_policy", case_id=cid, topic=topic),
        )
        ctx.policy_decided(code, pol_ev["evidence_ref"])
        ctx.handoff("policy-agent", "POLICY_APPLIED")

    # Branch A: Refund records exist (failed / pending)
    failed_refunds = [r for r in refunds if str(r.get("status", "")).lower() == "failed"]
    pending_refunds = [r for r in refunds if str(r.get("status", "")).lower() == "pending"]

    if failed_refunds:
        await apply_policy("refund_sla", "REFUND_FAILED_REISSUE")
        lines = [
            {
                "reason_code": "REFUND_FAILED_REISSUE",
                "amount_brl": round(float(r.get("amount_brl", captured_total)), 2),
                "entity_id": str(r.get("refund_id") or order_id),
            }
            for r in failed_refunds
        ]
        total_refund = round(sum(line["amount_brl"] for line in lines), 2)
        output = _build_output(
            cid,
            primary_issue="refund_failed",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            shipment_ids=shipment_ids,
            cause_code="REFUND_FAILED",
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=ctx.evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=total_refund,
            refund_lines=lines,
            resolution_actions=["REISSUE_REFUND"],
        )
        return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

    if pending_refunds:
        await apply_policy("refund_sla", "REFUND_PENDING_WITHIN_SLA")
        output = _build_output(
            cid,
            primary_issue="refund_pending",
            case_status="no_action",
            confidence=0.92,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            shipment_ids=shipment_ids,
            cause_code="REFUND_PENDING_WITHIN_SLA",
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=ctx.evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["INFORM_CUSTOMER_SLA"],
        )
        return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

    # Branch B: Canceled or unavailable order that was paid
    if order_status == "canceled" and captured_total > 0:
        await apply_policy("refund", "CANCELED_ORDER_FULL_REFUND")
        output = _build_output(
            cid,
            primary_issue="canceled_order_paid",
            case_status="action_required",
            confidence=0.96,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            shipment_ids=shipment_ids,
            cause_code="CANCELED_ORDER_PAID",
            responsible_parties=[{"party_type": "platform", "party_id": None}],
            evidence_refs=ctx.evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=captured_total,
            refund_lines=[
                {
                    "reason_code": "CANCELED_ORDER_PAID",
                    "amount_brl": captured_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["ISSUE_FULL_REFUND"],
        )
        return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

    if order_status == "unavailable" and captured_total > 0:
        await apply_policy("refund", "UNAVAILABLE_ORDER_FULL_REFUND")
        seller_party = seller_ids[0] if seller_ids else None
        output = _build_output(
            cid,
            primary_issue="unavailable_order_paid",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            shipment_ids=shipment_ids,
            cause_code="UNAVAILABLE_ORDER_PAID",
            responsible_parties=[{"party_type": "seller", "party_id": seller_party}],
            evidence_refs=ctx.evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=captured_total,
            refund_lines=[
                {
                    "reason_code": "UNAVAILABLE_ORDER_PAID",
                    "amount_brl": captured_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["ISSUE_FULL_REFUND"],
        )
        return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

    # Branch C: Payment anomalies (duplicate_charge, payment_mismatch, valid_split_payment)
    dup_pay = _detect_duplicate_capture(payments)
    if dup_pay is not None:
        await apply_policy("payments", "DUPLICATE_CAPTURE_REFUND")
        dup_amount = round(float(dup_pay.get("payment_value", 0.0)), 2)
        dup_ref = str(dup_pay.get("payment_reference") or order_id)
        output = _build_output(
            cid,
            primary_issue="duplicate_charge",
            case_status="action_required",
            confidence=0.96,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            shipment_ids=shipment_ids,
            cause_code="DUPLICATE_CAPTURE",
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=ctx.evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=dup_amount,
            refund_lines=[
                {
                    "reason_code": "DUPLICATE_CAPTURE",
                    "amount_brl": dup_amount,
                    "entity_id": dup_ref,
                }
            ],
            resolution_actions=["REFUND_DUPLICATE_CAPTURE"],
        )
        return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

    if payments and items and captured_total > expected_total + 0.01:
        await apply_policy("payments", "OVERCHARGE_DIFFERENCE_REFUND")
        diff = round(captured_total - expected_total, 2)
        output = _build_output(
            cid,
            primary_issue="payment_mismatch",
            case_status="action_required",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            shipment_ids=shipment_ids,
            cause_code="PAYMENT_OVERCHARGE",
            responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
            evidence_refs=ctx.evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=diff,
            refund_lines=[
                {
                    "reason_code": "PAYMENT_OVERCHARGE",
                    "amount_brl": diff,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["REFUND_OVERCHARGE"],
        )
        return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

    if len(captured) > 1 and items and abs(captured_total - expected_total) <= 0.01:
        await apply_policy("payments", "VALID_SPLIT_PAYMENT")
        output = _build_output(
            cid,
            primary_issue="valid_split_payment",
            case_status="no_action",
            confidence=0.95,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            shipment_ids=shipment_ids,
            cause_code="VALID_SPLIT_PAYMENT",
            responsible_parties=[{"party_type": "customer", "party_id": customer_id}],
            evidence_refs=ctx.evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["EXPLAIN_SPLIT_PAYMENT"],
        )
        return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

    # Branch D: Delivery / Shipment analysis
    est_raw = (
        shipment_data.get("estimated_delivery_date")
        or order_data.get("order_estimated_delivery_date")
    )
    est_dt = _parse_dt(est_raw)
    deliv_dt = _parse_dt(authoritative_delivered_at)
    if deliv_dt is not None and est_dt is not None:
        await apply_policy("late_delivery", "CHECK_LATE_DELIVERY_SLA")
        if deliv_dt.date() > est_dt.date():
            handed_dt = _parse_dt(
                shipment_data.get("handed_to_carrier_at")
                or order_data.get("order_delivered_carrier_date")
            )
            limit_dts = [
                dt
                for dt in (_parse_dt(i.get("shipping_limit_date")) for i in items)
                if dt is not None
            ]
            max_limit = max(limit_dts) if limit_dts else _parse_dt(
                shipment_data.get("shipping_limit_date")
            )
            if handed_dt is not None and max_limit is not None and handed_dt > max_limit:
                issue = "late_delivery_seller"
                cause = "SELLER_LATE_HANDOFF"
                party = {"party_type": "seller", "party_id": seller_ids[0] if seller_ids else None}
            else:
                issue = "late_delivery_logistics"
                cause = "LOGISTICS_DELAY"
                party = {
                    "party_type": "logistics_provider",
                    "party_id": shipment_data.get("carrier_id"),
                }
            output = _build_output(
                cid,
                primary_issue=issue,
                case_status="action_required",
                confidence=0.93,
                order_ids=[order_id],
                item_ids=item_ids,
                seller_ids=seller_ids,
                payment_references=payment_refs,
                shipment_ids=shipment_ids,
                cause_code=cause,
                responsible_parties=[party],
                evidence_refs=ctx.evidence_refs,
                data_conflicts=data_conflicts,
                recommended_refund_brl=freight_total,
                refund_lines=[
                    {
                        "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                        "amount_brl": freight_total,
                        "entity_id": order_id,
                    }
                ],
                resolution_actions=["REFUND_FREIGHT"],
            )
            return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

        # Delivered on or before estimated date -> customer claim is unsupported
        output = _build_output(
            cid,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.93,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            shipment_ids=shipment_ids,
            cause_code="DELIVERED_ON_TIME",
            responsible_parties=[{"party_type": "customer", "party_id": customer_id}],
            evidence_refs=ctx.evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["CLOSE_WITH_EVIDENCE"],
        )
        return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

    # Branch E: Customer claimed payment/canceled/unavailable issue but evidence contradicts it
    if intent == "payment" and payments and items and abs(captured_total - expected_total) <= 0.01:
        output = _build_output(
            cid,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.9,
            order_ids=[order_id],
            item_ids=item_ids,
            seller_ids=seller_ids,
            payment_references=payment_refs,
            shipment_ids=shipment_ids,
            cause_code="PAYMENT_MATCHES_ORDER_TOTAL",
            responsible_parties=[{"party_type": "customer", "party_id": customer_id}],
            evidence_refs=ctx.evidence_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["CLOSE_WITH_EVIDENCE"],
        )
        return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

    # Default fallback if evidence is incomplete
    output = _build_output(
        cid,
        primary_issue="insufficient_evidence",
        case_status="needs_investigation",
        confidence=0.25,
        order_ids=[order_id],
        item_ids=item_ids,
        seller_ids=seller_ids,
        payment_references=payment_refs,
        shipment_ids=shipment_ids,
        cause_code="INCOMPLETE_EVIDENCE",
        responsible_parties=[{"party_type": "unknown", "party_id": None}],
        evidence_refs=ctx.evidence_refs,
        data_conflicts=data_conflicts,
        recommended_refund_brl=0.0,
        refund_lines=[],
        resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
    )
    return _verify_and_finalize(output, ctx, set(ctx.evidence_refs))

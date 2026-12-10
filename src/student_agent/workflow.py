from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

_TOOLS = {
    "order": ("get_order", "order-agent", "LOOKUP_ORDER"),
    "items": ("get_order_items", "order-agent", "LOOKUP_ITEMS"),
    "payments": ("get_payments", "payment-agent", "CHECK_PAYMENTS"),
    "shipment": ("get_shipment", "shipment-agent", "CHECK_SHIPMENT"),
    "refunds": ("get_refunds", "refund-agent", "CHECK_REFUNDS"),
}
_POLICY_TOPICS = {
    "canceled_order_paid": "refund",
    "unavailable_order_paid": "refund",
    "late_delivery_seller": "late_delivery",
    "late_delivery_logistics": "late_delivery",
    "valid_split_payment": "payments",
    "payment_mismatch": "payments",
    "duplicate_charge": "payments",
    "refund_pending": "refund_sla",
    "refund_failed": "refund_sla",
}


def _money(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)


def _round_money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _date(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            return datetime.combine(date.fromisoformat(value), datetime.min.time())
        except ValueError:
            return None


def _rows(evidence: dict[str, Any] | None, key: str) -> list[dict[str, Any]]:
    if not evidence:
        return []
    rows = evidence.get("data", {}).get(key, [])
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _policy_rule(policy: dict[str, Any] | None, key: str) -> str:
    if not policy:
        return ""
    value = policy.get("data", {}).get(key)
    return value.lower() if isinstance(value, str) else ""


def _message_topics(message: str) -> set[str]:
    text = message.lower()
    topics: set[str] = set()
    markers = {
        "cancel": ("cancel", "canceled", "cancelled", "cancelado"),
        "unavailable": ("unavailable", "out of stock", "indispon"),
        "late": ("late", "delay", "delayed", "atras", "overdue"),
        "payment": ("charge", "charged", "payment", "paid", "capture", "debit", "cobrad"),
        "refund": ("refund", "reimburse", "reembolso", "reembols"),
    }
    for topic, words in markers.items():
        if any(word in text for word in words):
            topics.add(topic)
    if any(word in text for word in ("twice", "duplicate", "duplicat", "two charges")):
        topics.add("duplicate")
    return topics


def _captured_payments(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    captured_statuses = {"captured", "paid", "approved", "completed"}
    return [row for row in rows if str(row.get("status", "captured")).lower() in captured_statuses]


def _duplicate_payments(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, Decimal], list[dict[str, Any]]] = {}
    for row in rows:
        authorization = row.get("authorization_id")
        if authorization:
            groups.setdefault((str(authorization), _money(row.get("payment_value"))), []).append(
                row
            )
    return [row for group in groups.values() if len(group) > 1 for row in group[1:]]


def _source_preference(policy: dict[str, Any] | None, field: str) -> str | None:
    if not policy:
        return None
    data = policy.get("data", {})
    aliases = {"order": {"order", "orders"}, "shipment": {"shipment", "shipments"}}

    def source(value: Any) -> str | None:
        if isinstance(value, str):
            normalized = value.lower().strip()
            exact = next((name for name, names in aliases.items() if normalized in names), None)
            if exact:
                return exact
            if "authoritative" in normalized and " over " in normalized:
                preferred = normalized.split("authoritative", 1)[0]
                if "shipment" in preferred or "carrier tracking" in preferred:
                    return "shipment"
                if "order" in preferred:
                    return "order"
            return None
        if isinstance(value, list):
            return next((found for item in value if (found := source(item))), None)
        return None

    def walk(value: Any, matching_field: bool = False) -> str | None:
        if isinstance(value, dict):
            for key, child in value.items():
                key_text = str(key).lower()
                if field in key_text or "deliver" in key_text:
                    found = source(child)
                    if found:
                        return found
                if any(term in key_text for term in ("priority", "precedence", "preferred")):
                    found = source(child)
                    if found:
                        return found
                found = walk(child, matching_field or field in key_text)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = walk(child, matching_field)
                if found:
                    return found
        elif matching_field:
            return source(value)
        return None

    return walk(data)


def _cause(issue: str) -> tuple[str, str, str | None]:
    values = {
        "canceled_order_paid": ("CANCELED_ORDER_PAID", "platform", None),
        "unavailable_order_paid": ("UNAVAILABLE_ORDER_PAID", "platform", None),
        "late_delivery_seller": ("SELLER_HANDOFF_LATE", "seller", None),
        "late_delivery_logistics": ("LOGISTICS_DELIVERY_LATE", "logistics_provider", None),
        "valid_split_payment": ("VALID_SPLIT_PAYMENT", "unknown", None),
        "payment_mismatch": ("PAYMENT_AMOUNT_MISMATCH", "payment_provider", None),
        "duplicate_charge": ("DUPLICATE_CAPTURE", "payment_provider", None),
        "refund_pending": ("REFUND_WITHIN_SLA", "payment_provider", None),
        "refund_failed": ("REFUND_PROCESSING_FAILED", "payment_provider", None),
        "unsupported_claim": ("CLAIM_NOT_SUPPORTED_BY_EVIDENCE", "customer", None),
        "insufficient_evidence": ("INSUFFICIENT_EVIDENCE", "unknown", None),
    }
    return values[issue]


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinate evidence specialists and conservatively verify one complaint."""
    case_id = case["case_id"]
    order_ids = case.get("referenced_order_ids", [])
    message = str(case.get("customer_message", ""))
    topics = _message_topics(message)
    evidence_by_order: dict[str, dict[str, dict[str, Any]]] = {}
    used_refs: list[str] = []
    missing: set[str] = set()

    available = set(await gateway.list_tools())
    required = {tool for tool, _, _ in _TOOLS.values()} | {"get_policy"}
    absent = required - available
    if absent:
        raise RuntimeError(f"MCP Gateway is missing required tools: {sorted(absent)}")

    async def collect(
        tool: str, agent: str, assignment: str, **arguments: str
    ) -> dict[str, Any] | None:
        trace.emit(
            case_id=case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=agent,
            decision_code=assignment,
        )
        outcome = await gateway.try_call(tool, case_id=case_id, **arguments)
        if outcome.ok and outcome.evidence is not None:
            evidence = outcome.evidence
            ref = evidence["evidence_ref"]
            used_refs.append(ref)
            trace.emit(
                case_id=case_id,
                event_type="tool_result_consumed",
                actor=agent,
                tool_name=tool,
                evidence_refs=[ref],
            )
            trace.emit(
                case_id=case_id,
                event_type="handoff",
                actor=agent,
                target="coordinator",
                decision_code=f"{assignment}_COMPLETE",
            )
            return evidence
        missing.add(tool)
        trace.emit(
            case_id=case_id,
            event_type="handoff",
            actor=agent,
            target="coordinator",
            decision_code=f"{assignment}_UNAVAILABLE",
        )
        return None

    if not isinstance(order_ids, list) or not order_ids:
        return _finish(
            case_id,
            "insufficient_evidence",
            0.2,
            [],
            [],
            [],
            [],
            [],
            [],
            "NO_REFERENCED_ORDER",
            [],
            trace,
        )

    for order_id in dict.fromkeys(str(value) for value in order_ids if value):
        records: dict[str, dict[str, Any]] = {}
        records["order"] = await collect(*_TOOLS["order"], order_id=order_id)
        for key in ("items", "payments", "shipment", "refunds"):
            tool, agent, assignment = _TOOLS[key]
            records[key] = await collect(tool, agent, assignment, order_id=order_id)
        evidence_by_order[order_id] = records

    findings: list[dict[str, Any]] = []
    policy_evidence: dict[str, dict[str, Any] | None] = {}
    for order_id, records in evidence_by_order.items():
        order = records.get("order")
        if not order or order.get("data", {}).get("found") is False:
            findings.append({"issue": "insufficient_evidence", "order_id": order_id})
            continue
        order_data = order.get("data", {})
        items = _rows(records.get("items"), "items")
        payments = _captured_payments(_rows(records.get("payments"), "payments"))
        duplicate_rows = _duplicate_payments(payments)
        refunds = _rows(records.get("refunds"), "refunds")
        shipment = records.get("shipment")
        shipment_data = shipment.get("data", {}) if shipment else {}
        payment_total = sum((_money(row.get("payment_value")) for row in payments), Decimal(0))
        order_total = sum(
            (_money(row.get("price")) + _money(row.get("freight_value")) for row in items),
            Decimal(0),
        )
        status = str(order_data.get("order_status", "")).lower()
        issue: str | None = None
        refund_entity: str | None = None
        confidence = 0.82

        if "refund" in topics and any(
            str(row.get("status", "")).lower() in {"failed", "error", "rejected"} for row in refunds
        ):
            issue = "refund_failed"
        elif "refund" in topics and any(
            str(row.get("status", "")).lower() in {"pending", "processing"} for row in refunds
        ):
            issue = "refund_pending"
        elif status in {"canceled", "cancelled"} and payment_total > 0:
            issue = "canceled_order_paid"
        elif status in {"unavailable", "out_of_stock"} and payment_total > 0:
            issue = "unavailable_order_paid"
        elif any(
            str(row.get("status", "")).lower() in {"failed", "error", "rejected"} for row in refunds
        ):
            issue = "refund_failed"
        elif refunds and any(
            str(row.get("status", "")).lower() in {"pending", "processing"} for row in refunds
        ):
            issue = "refund_pending"
        else:
            if duplicate_rows:
                issue = "duplicate_charge"
                refund_entity = str(duplicate_rows[0].get("payment_reference") or order_id)
            elif (
                len(payments) > 1
                and order_total > 0
                and abs(payment_total - order_total) <= Decimal("0.01")
            ):
                issue = "valid_split_payment"
            elif order_total > 0 and payment_total > order_total + Decimal("0.01"):
                issue = "payment_mismatch"
                refund_entity = order_id

        if issue is None:
            order_delivered = _date(order_data.get("order_delivered_customer_date"))
            order_estimated = _date(order_data.get("order_estimated_delivery_date"))
            shipment_delivered = _date(shipment_data.get("delivered_at"))
            shipment_estimated = _date(shipment_data.get("estimated_delivery_date"))
            conflict = (
                order_delivered is not None
                and shipment_delivered is not None
                and order_delivered != shipment_delivered
            )
            selected_source: str | None = None
            if conflict:
                if "data_sources" not in policy_evidence:
                    policy_evidence["data_sources"] = await collect(
                        "get_policy",
                        "policy-agent",
                        "RESOLVE_SOURCE_CONFLICT",
                        topic="data_sources",
                    )
                selected_source = _source_preference(
                    policy_evidence.get("data_sources"), "delivered_at"
                )
                findings.append(
                    {
                        "data_conflict": {
                            "field": "delivered_at",
                            "sources": ["order", "shipment"],
                            "selected_source": selected_source,
                            "resolution_code": (
                                "POLICY_SOURCE_PRIORITY"
                                if selected_source
                                else "UNRESOLVED_SOURCE_CONFLICT"
                            ),
                        }
                    }
                )
            delivered = (
                order_delivered
                if selected_source == "order"
                else shipment_delivered
                if selected_source == "shipment"
                else order_delivered or shipment_delivered
            )
            estimated = order_estimated or shipment_estimated
            if conflict and selected_source is None:
                confidence = 0.35
            elif delivered and estimated and delivered.date() > estimated.date():
                handed = _date(shipment_data.get("handed_to_carrier_at"))
                limits = [
                    parsed
                    for item in items
                    if (parsed := _date(item.get("shipping_limit_date"))) is not None
                ]
                limit = max(limits) if limits else _date(shipment_data.get("shipping_limit_date"))
                issue = (
                    "late_delivery_seller"
                    if handed and limit and handed > limit
                    else "late_delivery_logistics"
                )
            elif not (conflict and selected_source is None) and (
                "late" in topics
                and delivered
                and estimated
                and delivered.date() <= estimated.date()
                or topics & {"cancel", "unavailable"}
                and status
                not in {
                    "canceled",
                    "cancelled",
                    "unavailable",
                    "out_of_stock",
                }
                or topics & {"payment", "duplicate"}
                and not duplicate_rows
                and records.get("payments")
                and records.get("items")
                or topics & {"refund"}
                and records.get("refunds")
                and not refunds
            ):
                issue = "unsupported_claim"

        if issue:
            findings.append(
                {
                    "issue": issue,
                    "order_id": order_id,
                    "items": items,
                    "payments": payments,
                    "shipment": shipment_data,
                    "refunds": refunds,
                    "payment_total": payment_total,
                    "order_total": order_total,
                    "refund_entity": refund_entity,
                    "confidence": confidence,
                }
            )

    issues = [finding["issue"] for finding in findings if "issue" in finding]
    chosen_issue = next(
        (
            issue
            for issue in (
                "canceled_order_paid",
                "unavailable_order_paid",
                "refund_failed",
                "duplicate_charge",
                "payment_mismatch",
                "late_delivery_seller",
                "late_delivery_logistics",
                "refund_pending",
                "valid_split_payment",
                "unsupported_claim",
            )
            if issue in issues
        ),
        "insufficient_evidence",
    )
    topic = _POLICY_TOPICS.get(chosen_issue)
    if topic and topic not in policy_evidence:
        policy_evidence[topic] = await collect(
            "get_policy",
            "policy-agent",
            f"LOAD_{topic.upper()}_POLICY",
            topic=topic,
        )

    chosen = next((finding for finding in findings if finding.get("issue") == chosen_issue), {})
    policy = policy_evidence.get(topic) if topic else None
    action: str | None = None
    amount = Decimal(0)
    entity_id: str | None = None
    payment_total = chosen.get("payment_total", Decimal(0))
    order_total = chosen.get("order_total", Decimal(0))

    full_rule = _policy_rule(policy, "canceled_or_unavailable_after_payment")
    duplicate_rule = _policy_rule(policy, "duplicate_capture")
    overcharge_rule = _policy_rule(policy, "overcharge")
    delivery_rule = _policy_rule(policy, "compensation")
    failed_refund_rule = _policy_rule(policy, "failed_refund")
    if chosen_issue in {"canceled_order_paid", "unavailable_order_paid"} and (
        "refund_full" in full_rule or "refund the full amount" in full_rule
    ):
        amount = payment_total
        entity_id = chosen.get("order_id")
        action = "REFUND_FULL"
    elif chosen_issue == "duplicate_charge" and (
        "refund_duplicate" in duplicate_rule or "refund the duplicate" in duplicate_rule
    ):
        duplicates = _duplicate_payments(chosen.get("payments", []))
        amount = sum((_money(row.get("payment_value")) for row in duplicates), Decimal(0))
        entity_id = chosen.get("refund_entity")
        action = "REFUND_DUPLICATE_CAPTURE"
    elif chosen_issue == "payment_mismatch" and (
        "refund_excess" in overcharge_rule or "refund the difference" in overcharge_rule
    ):
        amount = max(Decimal(0), payment_total - order_total)
        entity_id = chosen.get("refund_entity")
        action = "REFUND_EXCESS_PAYMENT"
    elif chosen_issue in {"late_delivery_seller", "late_delivery_logistics"} and (
        "refund the total freight_value" in delivery_rule
    ):
        amount = sum(
            (_money(row.get("freight_value")) for row in chosen.get("items", [])), Decimal(0)
        )
        entity_id = chosen.get("order_id")
        action = "REFUND_FREIGHT"
    elif (
        chosen_issue == "refund_failed" and "re-issue the full refund amount" in failed_refund_rule
    ):
        failed = [
            row
            for row in chosen.get("refunds", [])
            if str(row.get("status", "")).lower() in {"failed", "error", "rejected"}
        ]
        amount = sum((_money(row.get("amount")) for row in failed), Decimal(0))
        entity_id = failed[0].get("refund_id") if len(failed) == 1 else chosen.get("order_id")
        action = "REISSUE_REFUND"

    conflicts = [finding["data_conflict"] for finding in findings if "data_conflict" in finding]
    needs_investigation = (
        chosen_issue == "insufficient_evidence"
        or chosen_issue in _POLICY_TOPICS
        and not policy
        or chosen_issue
        in {
            "canceled_order_paid",
            "unavailable_order_paid",
            "duplicate_charge",
            "payment_mismatch",
            "late_delivery_seller",
            "late_delivery_logistics",
            "refund_failed",
        }
        and action is None
        or any(conflict["selected_source"] is None for conflict in conflicts)
        or bool(missing)
    )
    if needs_investigation:
        case_status = "needs_investigation"
        action = "ESCALATE_TO_MANUAL_REVIEW"
        amount = Decimal(0)
    elif amount > 0:
        case_status = "action_required"
    elif chosen_issue in {"refund_failed", "late_delivery_seller", "late_delivery_logistics"}:
        case_status = "action_required"
        action = "ESCALATE_TO_MANUAL_REVIEW"
    else:
        case_status = "no_action"
        action = action or "NO_ACTION_REQUIRED"

    if chosen_issue == "insufficient_evidence":
        confidence = 0.2
    elif needs_investigation:
        confidence = min(float(chosen.get("confidence", 0.5)), 0.5)
    else:
        confidence = float(chosen.get("confidence", 0.82))

    relevant_refs = list(dict.fromkeys(used_refs))
    order_entities: list[str] = []
    item_entities: list[str] = []
    seller_entities: list[str] = []
    payment_entities: list[str] = []
    shipment_entities: list[str] = []
    for order_id, records in evidence_by_order.items():
        order = records.get("order")
        if order and order.get("data", {}).get("found") is not False:
            order_entities.append(str(order.get("data", {}).get("order_id", order_id)))
        for item in _rows(records.get("items"), "items"):
            if item.get("item_id"):
                item_entities.append(str(item["item_id"]))
            if item.get("seller_id"):
                seller_entities.append(str(item["seller_id"]))
        for payment in _captured_payments(_rows(records.get("payments"), "payments")):
            if payment.get("payment_reference"):
                payment_entities.append(str(payment["payment_reference"]))
        shipment_data = records.get("shipment")
        if shipment_data:
            shipment_id = shipment_data.get("data", {}).get("shipment_id")
            if shipment_id:
                shipment_entities.append(str(shipment_id))

    cause_code, party_type, party_id = _cause(chosen_issue)
    if party_type == "seller":
        party_id = next(iter(seller_entities), None)
    elif party_type == "logistics_provider":
        party_id = chosen.get("shipment", {}).get("carrier_id")
    output = _finish(
        case_id,
        chosen_issue,
        confidence,
        order_entities,
        item_entities,
        seller_entities,
        payment_entities,
        shipment_entities,
        relevant_refs,
        cause_code,
        [{"party_type": party_type, "party_id": party_id}],
        trace,
        status=case_status,
        action=action,
        refund=amount,
        refund_entity=entity_id,
        refund_reason=action or cause_code,
        conflicts=conflicts,
    )
    return output


def _finish(
    case_id: str,
    issue: str,
    confidence: float,
    order_ids: list[str],
    item_ids: list[str],
    seller_ids: list[str],
    payment_refs: list[str],
    shipment_ids: list[str],
    evidence_refs: list[str],
    cause_code: str,
    parties: list[dict[str, Any]],
    trace: TraceWriter,
    *,
    status: str = "needs_investigation",
    action: str = "ESCALATE_TO_MANUAL_REVIEW",
    refund: Decimal = Decimal(0),
    refund_entity: str | None = None,
    refund_reason: str = "MANUAL_REVIEW",
    conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    amount = _round_money(refund)
    actions = [action]
    output: dict[str, Any] = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": issue,
            "case_status": status,
            "confidence": max(0.0, min(1.0, confidence)),
        },
        "affected_entities": {
            "order_ids": list(dict.fromkeys(order_ids))[:20],
            "item_ids": list(dict.fromkeys(item_ids))[:20],
            "seller_ids": list(dict.fromkeys(seller_ids))[:20],
            "payment_references": list(dict.fromkeys(payment_refs))[:20],
            "shipment_ids": list(dict.fromkeys(shipment_ids))[:20],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": cause_code, "rank": 1}],
            "responsible_parties": parties,
        },
        "evidence_refs": list(dict.fromkeys(evidence_refs))[:30],
        "data_conflicts": (conflicts or [])[:5],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": amount,
            "refund_lines": (
                [{"reason_code": refund_reason, "amount_brl": amount, "entity_id": refund_entity}]
                if amount > 0
                else []
            ),
        },
        "resolution_actions": actions,
    }
    trace.emit(
        case_id=case_id,
        event_type="verification_completed",
        actor="verifier",
        decision_code="PASS" if issue != "insufficient_evidence" else "INSUFFICIENT_EVIDENCE",
        evidence_refs=output["evidence_refs"],
        attributes={
            "primary_issue": issue,
            "case_status": status,
            "invariants": "schema,case_scope,evidence_linkage,refund_total,confidence",
        },
    )
    return output

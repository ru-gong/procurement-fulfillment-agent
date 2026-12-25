"""Codified, testable procurement fulfillment & communication rules."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from pfa.core.calendar_utils import DEFAULT_TZ, aware, local_day_key


SEVEN_READINESS_CHECKS: tuple[str, ...] = (
    "batch_identity_verified",
    "internal_owner_bound",
    "order_scope_verified",
    "payment_terms_verified",
    "target_date_verified",
    "history_reviewed",
    "supplier_contact_verified",
)

PROTECTED_MAIN_FIELDS: frozenset[str] = frozenset(
    {
        "quantity",
        "required_arrival",
        "payment_status",
        "technical_approval",
        "quality_release",
    }
)

PLAIN_POLITE_ACKS: frozenset[str] = frozenset(
    {"好的", "收到", "好", "ok", "OK", "明白", "了解", "嗯", "谢谢", "感谢", "got it", "noted", "thanks"}
)

FOUR_LOGISTICS_NODES: tuple[str, ...] = (
    "supplier_warehouse",
    "dispatched",
    "customs_or_hub",
    "buyer_destination",
)


def should_chase_within_agreed_window(
    *,
    agreed_feedback_deadline: datetime | str | None,
    now: datetime | str,
    new_material_risk: bool = False,
    owner_requested: bool = False,
    tz: str | ZoneInfo = DEFAULT_TZ,
) -> dict[str, Any]:
    """Enforce 'acknowledge first, do not re-chase before agreed feedback deadline'."""
    if agreed_feedback_deadline is None:
        return {"chase": True, "mode": "normal_followup", "reason": "no_agreed_feedback_window"}
    deadline = aware(agreed_feedback_deadline, tz)
    current = aware(now, tz)
    if owner_requested:
        return {"chase": True, "mode": "owner_override", "reason": "explicit_owner_request"}
    if new_material_risk:
        return {"chase": True, "mode": "risk_escalation", "reason": "new_material_delivery_risk"}
    if current > deadline:
        return {"chase": True, "mode": "overdue_feedback", "reason": "agreed_feedback_deadline_passed"}
    return {
        "chase": False,
        "mode": "acknowledge_only",
        "reason": "within_agreed_feedback_window",
        "deadline": deadline.isoformat(timespec="seconds"),
    }


def standard_part_delay_question(*, explicit_split_proposed: bool = False) -> str:
    """Standard parts/IC default to full-batch tracking; do not suggest splits unprompted."""
    if explicit_split_proposed:
        return "请确认分批方案对应的首批数量、首批发货日期及余料交付安排，确认后我方再内部评估。"
    return "如果整批来不及，有没有其他方案？"


def should_prepare_courtesy_reply(
    *,
    supplier_gave_substantive_answer: bool,
    we_already_replied: bool,
    latest_supplier_text: str,
) -> bool:
    """Prepare a short polite acknowledgement after substantive answers; avoid thank-you loops."""
    cleaned = latest_supplier_text.strip().rstrip("。.!！👌👍🙏")
    if we_already_replied and cleaned in PLAIN_POLITE_ACKS:
        return False
    return supplier_gave_substantive_answer and not we_already_replied


def should_mention_contact_today(
    verified_send_history: Iterable[dict[str, Any]],
    *,
    group: str,
    contact: str,
    now: datetime | str,
    tz: str | ZoneInfo = DEFAULT_TZ,
) -> bool:
    """Mention via native @ parameter only on the first verified send of the local day.

    Drafts, queued, failed, or uncertain sends never count as contacted.
    """
    today = local_day_key(now, tz)
    for record in verified_send_history:
        if record.get("status") != "verified_sent":
            continue
        if record.get("group") != group or record.get("contact") != contact:
            continue
        sent_at = record.get("sent_at")
        if sent_at and local_day_key(sent_at, tz) == today:
            return False
    return True


def compute_arrival_target_gap(
    *,
    required_arrival: str | None,
    supplier_plan_date: str | None,
    plan_node: str,
    today: date,
) -> dict[str, Any]:
    """Compare only same-destination arrival dates; never mix ship/hub dates with arrival target."""
    result: dict[str, Any] = {
        "calculable": False,
        "gap_days": None,
        "target_days_remaining": None,
        "note": "",
    }
    if required_arrival:
        req = date.fromisoformat(required_arrival)
        result["target_days_remaining"] = (req - today).days
    if not required_arrival or not supplier_plan_date:
        result["note"] = "missing_required_or_supplier_date"
        return result
    if plan_node != "buyer_destination":
        result["note"] = f"node_mismatch:{plan_node}_cannot_compare_against_buyer_destination"
        return result
    req = date.fromisoformat(required_arrival)
    plan = date.fromisoformat(supplier_plan_date)
    gap = (plan - req).days
    result["calculable"] = True
    result["gap_days"] = gap
    if gap > 0:
        result["note"] = f"projected_late_by_{gap}_days"
    elif gap < 0:
        result["note"] = f"projected_early_by_{abs(gap)}_days"
    else:
        result["note"] = "on_target"
    return result


def detect_protected_field_overwrite(
    *,
    before: dict[str, Any],
    proposed_patch: dict[str, Any],
    protected_fields: Iterable[str] = PROTECTED_MAIN_FIELDS,
) -> list[str]:
    """Return any protected business fields that an automated patch attempted to modify."""
    protected = set(protected_fields)
    violations = []
    for key, value in proposed_patch.items():
        if key in protected and before.get(key) != value:
            violations.append(key)
    return sorted(violations)

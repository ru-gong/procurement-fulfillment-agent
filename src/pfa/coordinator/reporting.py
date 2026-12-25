"""Stage 6B: 21:00 concise 4-section daily brief & 09:30 business-first morning briefing."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from pfa.coordinator.escalation import verify_five_point_recovery
from pfa.core.calendar_utils import aware, in_morning_window, stamp
from pfa.core.config import ScheduleConfig
from pfa.core.security import atomic_json_write, ensure_private_dir, read_json


VALID_CHANGE_KINDS = frozenset({"technical", "business_result"})


class ReportingError(ValueError):
    """Raised when a structured nightly report fails schema or recovery proof validation."""


class ReportingEngine:
    """Format owner-facing business summaries while filtering out technical housekeeping noise."""

    def __init__(self, *, runtime_dir: str | Path, timezone: str, schedule: ScheduleConfig) -> None:
        self.reports_dir = ensure_private_dir(Path(runtime_dir) / "nightly_reviews" / "reports")
        self.timezone = timezone
        self.schedule = schedule

    @staticmethod
    def compose_four_part_brief(
        *,
        batch_label: str,
        last_followup: str,
        latest_reply_and_judgment: str,
        current_target: str,
        next_plan: str,
        verified_cutoff: str | None = None,
        read_gap_note: str | None = None,
    ) -> str:
        """Render the concise 4-section owner brief; preserves verified history even when live read stalls."""
        lines = [f"【{batch_label}】"]
        lines.append(f"- 上次跟踪：{last_followup}")
        reply_line = latest_reply_and_judgment
        if verified_cutoff:
            reply_line += f"（已核资料截止：{verified_cutoff}）"
        if read_gap_note:
            reply_line += f"；最新读取缺口：{read_gap_note}"
        lines.append(f"- 最新答复：{reply_line}")
        lines.append(f"- 当前目标：{current_target}")
        lines.append(f"- 本次计划：{next_plan}")
        return "\n".join(lines)

    def write_nightly_report(
        self,
        *,
        report_date: str,
        changes: list[dict[str, Any]],
        open_items: list[dict[str, Any]],
        confirmations: list[dict[str, Any]],
    ) -> Path:
        """Validate and persist a structured 02:00 nightly inspection report (0600)."""
        for item in changes:
            kind = item.get("kind")
            if kind not in VALID_CHANGE_KINDS:
                raise ReportingError(f"invalid_change_kind:{kind}")
            if not item.get("text"):
                raise ReportingError("change_text_required")
            if kind == "business_result":
                if not item.get("impact") or not item.get("next_action"):
                    raise ReportingError("business_result_requires_impact_and_next_action")
                if item.get("recovery") is True:
                    ok, missing = verify_five_point_recovery(item.get("verification"))
                    if not ok:
                        raise ReportingError(f"recovery_claim_missing_five_point_proofs:{missing}")

        for item in open_items:
            if item.get("kind") != "business_blocker":
                raise ReportingError("open_items_must_be_business_blocker")
            if not all(item.get(k) for k in ("text", "impact", "next_action")):
                raise ReportingError("business_blocker_missing_fields")

        for item in confirmations:
            if item.get("kind") != "owner_decision":
                raise ReportingError("confirmations_must_be_owner_decision")
            if not all(item.get(k) for k in ("text", "impact", "decision")):
                raise ReportingError("owner_decision_missing_fields")

        payload = {
            "report_date": report_date,
            "changes": changes,
            "open_items": open_items,
            "confirmations": confirmations,
        }
        target = self.reports_dir / f"{report_date}.json"
        return atomic_json_write(target, payload)

    def compose_morning_brief(
        self,
        *,
        report_date: str,
        now: datetime | str | None = None,
        enforce_window: bool = True,
    ) -> dict[str, Any]:
        """Compose 09:30–12:00 morning message. Strictly omits technical housekeeping; silent on no_change."""
        current = aware(now, self.timezone)
        if enforce_window and not in_morning_window(
            current,
            start=self.schedule.morning_report_window_start,
            end=self.schedule.morning_report_window_end,
            tz=self.timezone,
        ):
            return {"status": "outside_morning_window", "should_send": False, "body": ""}

        raw = read_json(self.reports_dir / f"{report_date}.json")
        if raw is None:
            return {"status": "no_report", "should_send": False, "body": ""}

        # Filter out 'technical' housekeeping items completely from owner-facing morning report.
        business_changes = [c for c in raw.get("changes", []) if c.get("kind") == "business_result"]
        blockers = [b for b in raw.get("open_items", []) if b.get("kind") == "business_blocker"]
        decisions = [d for d in raw.get("confirmations", []) if d.get("kind") == "owner_decision"]

        if not business_changes and not blockers and not decisions:
            return {"status": "no_change", "should_send": False, "body": ""}

        sections: list[str] = [f"【交付跟单早间汇报 | {report_date}】"]
        if business_changes:
            sections.append("一、已处理及业务变化")
            for item in business_changes:
                parts = list(dict.fromkeys([item["text"], item["impact"], item["next_action"]]))
                sections.append("- " + "；".join(parts))
        if blockers:
            sections.append("二、仍需跟进")
            for item in blockers:
                parts = list(dict.fromkeys([item["text"], item["impact"], item["next_action"]]))
                sections.append("- " + "；".join(parts))
        if decisions:
            sections.append("三、需要你确认")
            for item in decisions:
                parts = list(dict.fromkeys([item["text"], item["impact"], item["decision"]]))
                sections.append("- " + "；".join(parts))

        return {
            "status": "ready",
            "should_send": True,
            "counts": {
                "business_changes": len(business_changes),
                "open_items": len(blockers),
                "confirmations": len(decisions),
            },
            "body": "\n".join(sections),
            "composed_at": stamp(current, self.timezone),
        }

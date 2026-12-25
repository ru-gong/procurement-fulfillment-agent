"""Parameterized configuration loader with fail-closed validation and PFA_* env overrides."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any

from pfa.core.security import IdentityPolicy, SecurityError, ensure_private_dir, reject_symlinks


DEFAULT_FIELD_MAP: dict[str, dict[str, str]] = {
    "intake": {
        "group_name": "External Group Name",
        "buyer": "Buyer",
        "rd_requesters": "R&D Requesters",
        "scope": "Tracking Scope",
        "target_arrival": "Target Arrival Date",
        "links": "Reference Links",
        "priority": "Priority",
        "summary": "Handoff Summary",
        "summary_version": "Summary Version",
        "missing_items": "Missing Items",
        "status": "Application Status",
    },
    "main": {
        "supplier": "Supplier",
        "model": "Part / Model",
        "quantity": "Batch Quantity",
        "required_arrival": "Required Arrival Date",
        "supplier_ship_date": "Supplier Ship Plan",
        "supplier_arrival_date": "Supplier Arrival Plan",
        "plan_certainty": "Plan Certainty",
        "stage": "Current Stage",
        "status": "Tracking Status",
        "latest_progress": "Latest Progress",
        "risk_level": "Risk Level",
        "risk_reason": "Risk & Impact",
        "pending_items": "Pending Items",
        "received_quantity": "Received Quantity",
    },
    "details": {
        "event_id": "External Event ID",
        "summary": "Message / Action Summary",
        "source_notes": "Source Attribution",
        "batch_link": "Delivery Batch",
        "application_link": "Intake Application",
        "source_type": "Source Type",
    },
}


@dataclass(frozen=True)
class ScheduleConfig:
    business_hours_start: str = "09:30"
    business_hours_end: str = "22:00"
    daily_digest_time: str = "21:00"
    morning_report_window_start: str = "09:30"
    morning_report_window_end: str = "12:00"
    intake_poll_seconds: int = 60
    fallback_reconcile_minutes: int = 30
    post_send_high_freq_minutes: int = 30
    escalation_level1_hours: int = 2
    escalation_level2_hours: int = 24
    silent_stall_grace_minutes: int = 75
    silent_stall_steady_minutes: int = 5
    holiday_dates: tuple[str, ...] = ()
    extra_workdays: tuple[str, ...] = ()


@dataclass(frozen=True)
class PolicyConfig:
    require_human_supplier_approval: bool = True
    allow_auto_resend_on_unknown: bool = False
    mention_once_per_local_day: bool = True
    protected_main_fields: tuple[str, ...] = (
        "quantity",
        "required_arrival",
        "payment_status",
        "technical_approval",
        "quality_release",
    )


@dataclass(frozen=True)
class FulfillmentConfig:
    timezone: str
    runtime_dir: Path
    identity: IdentityPolicy
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    adapters: dict[str, Any] = field(default_factory=dict)

    @property
    def db_path(self) -> Path:
        return self.runtime_dir / "coordinator.db"

    @property
    def field_map(self) -> dict[str, dict[str, str]]:
        configured = self.adapters.get("ledger", {}).get("field_map")
        if isinstance(configured, dict):
            merged = {k: dict(v) for k, v in DEFAULT_FIELD_MAP.items()}
            for table, mapping in configured.items():
                if isinstance(mapping, dict):
                    merged.setdefault(table, {}).update(mapping)
            return merged
        return {k: dict(v) for k, v in DEFAULT_FIELD_MAP.items()}


def load_config(path: str | Path, *, require_private: bool = False) -> FulfillmentConfig:
    """Load and validate a FulfillmentConfig JSON file."""
    cfg_path = Path(path).resolve()
    reject_symlinks(cfg_path)
    if require_private and (cfg_path.lstat().st_mode & 0o077):
        raise SecurityError("config_file_requires_0600")
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise SecurityError("unsupported_config_schema_version")

    runtime_raw = os.environ.get("PFA_RUNTIME_DIR") or raw.get("runtime_dir")
    if not runtime_raw:
        raise SecurityError("runtime_dir_required")
    runtime_path = Path(runtime_raw)
    if not runtime_path.is_absolute():
        runtime_path = (cfg_path.parent / runtime_path).resolve()
    runtime_dir = ensure_private_dir(runtime_path)

    ident = raw.get("identity") or {}
    identity = IdentityPolicy(
        app_id=str(ident.get("app_id", "")),
        profile=str(ident.get("profile", "")),
        bot_open_id=str(ident.get("bot_open_id", "")),
        owner_id=str(ident.get("owner_id", "")),
        owner_chat_id=str(ident.get("owner_chat_id", "")),
        authorized_submitters=tuple(ident.get("authorized_submitters") or ()),
        forbidden_app_ids=tuple(ident.get("forbidden_app_ids") or ()),
        forbidden_profiles=tuple(ident.get("forbidden_profiles") or ()),
    )
    identity.validate_startup()

    sched_raw = raw.get("schedule") or {}
    schedule = ScheduleConfig(
        business_hours_start=str(sched_raw.get("business_hours_start", "09:30")),
        business_hours_end=str(sched_raw.get("business_hours_end", "22:00")),
        daily_digest_time=str(sched_raw.get("daily_digest_time", "21:00")),
        morning_report_window_start=str(sched_raw.get("morning_report_window_start", "09:30")),
        morning_report_window_end=str(sched_raw.get("morning_report_window_end", "12:00")),
        intake_poll_seconds=int(sched_raw.get("intake_poll_seconds", 60)),
        fallback_reconcile_minutes=int(sched_raw.get("fallback_reconcile_minutes", 30)),
        post_send_high_freq_minutes=int(sched_raw.get("post_send_high_freq_minutes", 30)),
        escalation_level1_hours=int(sched_raw.get("escalation_level1_hours", 2)),
        escalation_level2_hours=int(sched_raw.get("escalation_level2_hours", 24)),
        silent_stall_grace_minutes=int(sched_raw.get("silent_stall_grace_minutes", 75)),
        silent_stall_steady_minutes=int(sched_raw.get("silent_stall_steady_minutes", 5)),
        holiday_dates=tuple(sched_raw.get("holiday_dates") or ()),
        extra_workdays=tuple(sched_raw.get("extra_workdays") or ()),
    )

    pol_raw = raw.get("policy") or {}
    policy = PolicyConfig(
        require_human_supplier_approval=bool(pol_raw.get("require_human_supplier_approval", True)),
        allow_auto_resend_on_unknown=bool(pol_raw.get("allow_auto_resend_on_unknown", False)),
        mention_once_per_local_day=bool(pol_raw.get("mention_once_per_local_day", True)),
        protected_main_fields=tuple(
            pol_raw.get(
                "protected_main_fields",
                ("quantity", "required_arrival", "payment_status", "technical_approval", "quality_release"),
            )
        ),
    )
    if policy.allow_auto_resend_on_unknown:
        raise SecurityError("auto_resend_on_unknown_is_forbidden")

    adapters = dict(raw.get("adapters") or {})
    return FulfillmentConfig(
        timezone=str(raw.get("timezone", "Asia/Shanghai")),
        runtime_dir=runtime_dir,
        identity=identity,
        schedule=schedule,
        policy=policy,
        adapters=adapters,
    )


def default_mock_config(runtime_dir: str | Path) -> FulfillmentConfig:
    """Create a fully valid local mock configuration for tests and E2E demos."""
    private_dir = ensure_private_dir(Path(runtime_dir).resolve())
    identity = IdentityPolicy(
        app_id="cli_mock_fulfillment_app",
        profile="mock-delivery-bot",
        bot_open_id="ou_mock_bot",
        owner_id="ou_owner_alice",
        owner_chat_id="oc_owner_p2p",
        authorized_submitters=("ou_owner_alice",),
    )
    return FulfillmentConfig(
        timezone="Asia/Shanghai",
        runtime_dir=private_dir,
        identity=identity,
        adapters={
            "llm": {"provider": "mock"},
            "ledger": {"provider": "memory"},
            "im_gateway": {"provider": "mock"},
        },
    )

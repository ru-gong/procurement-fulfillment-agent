"""Stage 6A: Continuous blocking escalation (2h/24h), silent-stall watchdog, and 5-point recovery proof."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pfa.core.calendar_utils import aware, stamp
from pfa.core.config import ScheduleConfig
from pfa.core.security import atomic_json_write, ensure_private_dir, read_json


FIVE_RECOVERY_PROOFS: tuple[str, ...] = ("read", "analyze", "ledger_write", "readback", "consume")


def verify_five_point_recovery(verification: dict[str, Any] | None) -> tuple[bool, list[str]]:
    """Business recovery claims require all five end-to-end proofs to be strictly True."""
    if not isinstance(verification, dict):
        return False, list(FIVE_RECOVERY_PROOFS)
    missing = [key for key in FIVE_RECOVERY_PROOFS if verification.get(key) is not True]
    return len(missing) == 0, missing


class BlockingEscalationEngine:
    """Durable tiered escalation for actual source/sync stalls without false alarms on quiet groups."""

    def __init__(self, *, runtime_dir: str | Path, timezone: str, schedule: ScheduleConfig) -> None:
        self.root = ensure_private_dir(Path(runtime_dir) / "blocking_escalations")
        self.state_path = self.root / "incidents.json"
        self.timezone = timezone
        self.schedule = schedule

    def _load(self) -> dict[str, Any]:
        return read_json(self.state_path, {"schema_version": 1, "incidents": {}})

    def _save(self, data: dict[str, Any]) -> None:
        atomic_json_write(self.state_path, data)

    def evaluate_blockage(
        self,
        *,
        scope_key: str,
        started_at: datetime | str,
        reason: str,
        now: datetime | str | None = None,
        checkpoint_overdue: bool = False,
    ) -> dict[str, Any]:
        """Compute escalation level (0/1/2) and emit deduplicated notice only when level advances."""
        current = aware(now, self.timezone)
        start_dt = aware(started_at, self.timezone)
        elapsed = current - start_dt
        level1 = timedelta(hours=self.schedule.escalation_level1_hours)
        level2 = timedelta(hours=self.schedule.escalation_level2_hours)

        if elapsed >= level2:
            level = 2
            action = "external_dependency_coordination"
        elif elapsed >= level1 or checkpoint_overdue:
            level = 1
            action = "agent_self_repair_and_owner_notice"
        else:
            level = 0
            action = "internal_observe_only"

        data = self._load()
        incident = data["incidents"].get(scope_key)
        notify = False
        if incident is None or incident.get("status") == "recovered":
            incident = {
                "scope_key": scope_key,
                "status": "open",
                "started_at": stamp(start_dt, self.timezone),
                "reason": reason,
                "highest_notified_level": 0,
                "current_level": level,
                "action": action,
                "updated_at": stamp(current, self.timezone),
            }
            if level > 0:
                incident["highest_notified_level"] = level
                notify = True
        else:
            incident["reason"] = reason
            incident["current_level"] = level
            incident["action"] = action
            incident["updated_at"] = stamp(current, self.timezone)
            if level > incident.get("highest_notified_level", 0):
                incident["highest_notified_level"] = level
                notify = True

        data["incidents"][scope_key] = incident
        self._save(data)
        return {"notify": notify, "level": level, "action": action, "incident": incident}

    def check_silent_stall(
        self,
        *,
        scope_key: str,
        last_poll_attempt_at: datetime | str,
        process_contract_verified: bool,
        long_job_running: bool = False,
        explicitly_stopped: bool = False,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Detect silent stall only when 30m poll contract misses >75m grace AND persists >=5m steady."""
        current = aware(now, self.timezone)
        if not process_contract_verified:
            return {"stalled": False, "status": "unknown_process_contract"}
        if long_job_running or explicitly_stopped:
            return {"stalled": False, "status": "excluded_normal_state"}

        last_dt = aware(last_poll_attempt_at, self.timezone)
        grace = timedelta(minutes=self.schedule.silent_stall_grace_minutes)
        steady = timedelta(minutes=self.schedule.silent_stall_steady_minutes)

        data = self._load()
        obs_key = f"stall_obs:{scope_key}"
        if current - last_dt <= grace:
            if obs_key in data["incidents"]:
                del data["incidents"][obs_key]
                self._save(data)
            return {"stalled": False, "status": "within_grace"}

        obs = data["incidents"].get(obs_key)
        if obs is None:
            data["incidents"][obs_key] = {"first_observed_at": stamp(current, self.timezone)}
            self._save(data)
            return {"stalled": False, "status": "observing_steady_window"}

        first_obs = aware(obs["first_observed_at"], self.timezone)
        if current - first_obs >= steady:
            return {
                "stalled": True,
                "status": "confirmed_silent_stall",
                "missed_since": stamp(last_dt, self.timezone),
                "observed_since": obs["first_observed_at"],
            }
        return {"stalled": False, "status": "observing_steady_window"}

    def mark_recovered(
        self,
        *,
        scope_key: str,
        verification: dict[str, bool],
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Close an open escalation incident ONLY after all 5 business proofs are verified True."""
        ok, missing = verify_five_point_recovery(verification)
        if not ok:
            return {"recovered": False, "missing_proofs": missing}
        data = self._load()
        incident = data["incidents"].get(scope_key)
        if not incident or incident.get("status") != "open":
            return {"recovered": False, "reason": "no_open_incident"}
        incident["status"] = "recovered"
        incident["recovery_verification"] = dict(verification)
        incident["recovered_at"] = stamp(now, self.timezone)
        self._save(data)
        return {"recovered": True, "notify_recovery_once": incident.get("highest_notified_level", 0) > 0, "incident": incident}

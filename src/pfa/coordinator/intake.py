"""Stage 1 & 2: Intake discovery, trusted submitter check, 7-point readiness gate, and activation."""
from __future__ import annotations

import re
from typing import Any

from pfa.adapters.ledger.base import LedgerAdapter
from pfa.core.calendar_utils import stamp
from pfa.core.rules import SEVEN_READINESS_CHECKS
from pfa.core.security import IdentityPolicy, content_hash
from pfa.core.store import CoordinationError, CoordinatorStore


CONFIRM_SUMMARY_RE = re.compile(
    r"^(?:(?:[A-Za-z0-9_-]+)\s+)?(?:确认接手摘要|确认交接|CONFIRM\s+HANDOFF)\s+(V\d+(?:[-_A-Za-z0-9]*)?)$",
    re.IGNORECASE,
)


class IntakeManager:
    """Manage intake discovery, versioned handoff summary confirmation, and formal activation."""

    def __init__(
        self,
        *,
        store: CoordinatorStore,
        ledger: LedgerAdapter,
        identity: IdentityPolicy,
    ) -> None:
        self.store = store
        self.ledger = ledger
        self.identity = identity

    def discover_applications(self) -> list[dict[str, Any]]:
        """Poll online intake table and register/update applications with trusted submitter verification."""
        records = self.ledger.list_records("intake")
        discovered: list[dict[str, Any]] = []
        for idx, rec in enumerate(records, start=1):
            rec_id = rec["record_id"]
            raw_fields = rec.get("fields") or {}
            logical = {
                "group_name": str(raw_fields.get(self.ledger.map_field("intake", "group_name")) or "").strip(),
                "buyer_id": str(raw_fields.get(self.ledger.map_field("intake", "buyer")) or "").strip(),
                "rd_requesters": list(raw_fields.get(self.ledger.map_field("intake", "rd_requesters")) or []),
                "scope": str(raw_fields.get(self.ledger.map_field("intake", "scope")) or "").strip(),
                "target_arrival": raw_fields.get(self.ledger.map_field("intake", "target_arrival")),
                "links": str(raw_fields.get(self.ledger.map_field("intake", "links")) or "").strip(),
                "priority": str(raw_fields.get(self.ledger.map_field("intake", "priority")) or "normal").strip(),
            }
            creator_id = rec.get("created_by")
            authorized = self.identity.is_authorized_submitter(creator_id)
            existing = self.store.get_application(rec_id)
            request_id = existing["request_id"] if existing else f"INTAKE-{idx:03d}-{rec_id[-6:].upper()}"
            app = self.store.upsert_application(
                record_id=rec_id,
                request_id=request_id,
                fields=logical,
                creator_id=creator_id,
                authorized=authorized,
                authorization_meta={
                    "trusted_creator_id": creator_id,
                    "authorized": authorized,
                    "verified_at": stamp(),
                },
            )
            discovered.append(app)
        return discovered

    def begin_handoff(self, record_id: str, *, group_key: str, buyer_chat_id: str) -> dict[str, Any]:
        """Move an authorized intake_review application into internal_handoff."""
        app = self.store.get_application(record_id)
        if app is None:
            raise CoordinationError(f"application_not_found:{record_id}")
        if not app["authorized"]:
            raise CoordinationError("cannot_start_handoff_unauthorized_application")
        if not app["fields"].get("group_name") or not app["fields"].get("buyer_id"):
            raise CoordinationError("missing_group_or_buyer")
        return self.store.transition_state(
            record_id,
            "internal_handoff",
            reason="group_and_buyer_uniquely_resolved",
            actor="coordinator",
            extra_updates={"group_key": group_key, "chat_id": buyer_chat_id},
        )

    def publish_handoff_summary(self, record_id: str, *, summary: str, version: str = "V1") -> dict[str, Any]:
        """Store versioned handoff summary with SHA-256 fingerprint and await explicit buyer confirmation."""
        self.store.save_summary(record_id, summary=summary, summary_version=version)
        app = self.store.transition_state(
            record_id,
            "awaiting_summary_confirm",
            reason=f"summary_{version}_published",
            actor="coordinator",
        )
        self.ledger.verified_update(
            "intake",
            record_id,
            {
                self.ledger.map_field("intake", "summary"): summary,
                self.ledger.map_field("intake", "summary_version"): version,
                self.ledger.map_field("intake", "status"): "awaiting_summary_confirm",
            },
        )
        return app

    def record_readiness_check(
        self,
        record_id: str,
        *,
        check_name: str,
        verified: bool,
        source_ref: str,
        actor: str = "coordinator",
    ) -> dict[str, Any]:
        """Record one deterministic readiness check. Never callable by an LLM."""
        if check_name not in SEVEN_READINESS_CHECKS:
            raise CoordinationError(f"unknown_readiness_check:{check_name}")
        if actor == "llm":
            raise CoordinationError("llm_cannot_write_readiness_checks")
        return self.store.set_readiness(
            record_id,
            {
                check_name: {
                    "verified": bool(verified),
                    "source_ref": source_ref,
                    "actor": actor,
                    "verified_at": stamp(),
                }
            },
        )

    def missing_readiness_checks(self, record_id: str) -> list[str]:
        app = self.store.get_application(record_id)
        if app is None:
            raise CoordinationError(f"application_not_found:{record_id}")
        readiness = app.get("readiness") or {}
        return [
            name
            for name in SEVEN_READINESS_CHECKS
            if not (isinstance(readiness.get(name), dict) and readiness[name].get("verified") is True)
        ]

    def process_buyer_confirmation(
        self,
        record_id: str,
        *,
        sender_id: str,
        message_id: str,
        text: str,
        replied_to_summary_hash: str | None = None,
    ) -> dict[str, Any]:
        """Accept only explicit versioned confirmation from the bound buyer; plain 'OK' never confirms."""
        app = self.store.get_application(record_id)
        if app is None:
            raise CoordinationError(f"application_not_found:{record_id}")
        if sender_id != app.get("buyer_id"):
            return {"confirmed": False, "reason": "sender_is_not_bound_buyer"}

        match = CONFIRM_SUMMARY_RE.fullmatch(text.strip())
        if not match:
            return {"confirmed": False, "reason": "plain_ack_or_non_confirmation_phrase"}

        spoken_version = match.group(1).upper()
        expected_version = str(app.get("summary_version") or "").upper()
        if spoken_version != expected_version:
            return {
                "confirmed": False,
                "reason": f"stale_summary_version:spoken={spoken_version},current={expected_version}",
            }
        expected_hash = app.get("summary_hash")
        if replied_to_summary_hash is not None and replied_to_summary_hash != expected_hash:
            return {"confirmed": False, "reason": "summary_content_hash_mismatch"}

        self.store.confirm_summary(
            record_id,
            confirmed_by=sender_id,
            expected_summary_hash=expected_hash,
            confirmed_message_id=message_id,
        )
        missing = self.missing_readiness_checks(record_id)
        if missing:
            return {"confirmed": True, "ready_to_activate": False, "missing_readiness": missing}

        updated = self.store.transition_state(
            record_id,
            "activating",
            reason=f"buyer_confirmed_{expected_version}_and_7_checks_passed",
            actor=sender_id,
        )
        return {"confirmed": True, "ready_to_activate": True, "application": updated}

    def complete_activation(
        self,
        record_id: str,
        *,
        subscription_ok: bool,
        first_read_aligned: bool,
        ledger_readback_ok: bool,
        state_persisted: bool,
    ) -> dict[str, Any]:
        """Promote activating -> tracking ONLY when all 4 activation proofs are true."""
        app = self.store.get_application(record_id)
        if app is None:
            raise CoordinationError(f"application_not_found:{record_id}")
        if app["state"] != "activating":
            raise CoordinationError(f"application_not_activating:{app['state']}")
        missing_readiness = self.missing_readiness_checks(record_id)
        if missing_readiness or not app.get("confirmed_hash") or app["confirmed_hash"] != app.get("summary_hash"):
            raise CoordinationError("activation_preconditions_unmet")

        checks = {
            "subscription_ok": subscription_ok,
            "first_read_aligned": first_read_aligned,
            "ledger_readback_ok": ledger_readback_ok,
            "state_persisted": state_persisted,
        }
        if not all(checks.values()):
            failed = [k for k, v in checks.items() if not v]
            raise CoordinationError(f"activation_verification_incomplete:{failed}")

        updated = self.store.transition_state(
            record_id,
            "tracking",
            reason="all_four_activation_proofs_verified",
            actor="coordinator",
            extra_updates={"technical_status": "healthy", "last_error": None},
        )
        self.ledger.verified_update(
            "intake",
            record_id,
            {self.ledger.map_field("intake", "status"): "tracking"},
        )
        return updated

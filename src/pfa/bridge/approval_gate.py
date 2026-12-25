"""Cryptographic Supplier Approval Gate (intentionally holds ZERO sending capability).

Binds human approval to the exact SHA-256 fingerprint of:
  - final message body
  - target group name
  - verified supplier contact
  - mention (@) policy
  - attachment content SHA-256 list
  - registered scope version & hash
Any change to any field invalidates approval immediately.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pfa.core.calendar_utils import stamp
from pfa.core.security import atomic_json_write, content_hash, ensure_private_dir, read_json


class ApprovalGateError(RuntimeError):
    """Raised when supplier draft scope or approval fingerprint validation fails."""


@dataclass(frozen=True)
class DraftScope:
    request_id: str
    group: str
    verified_contacts: tuple[str, ...]
    scope_version: str
    source_reference: str

    def scope_hash(self) -> str:
        return content_hash(
            {
                "request_id": self.request_id,
                "group": self.group,
                "verified_contacts": sorted(self.verified_contacts),
                "scope_version": self.scope_version,
                "source_reference": self.source_reference,
            }
        )


def compute_approval_fingerprint(
    *,
    request_id: str,
    group: str,
    contact: str,
    final_text: str,
    mention: bool,
    attachment_hashes: tuple[str, ...] = (),
    scope_version: str,
    scope_hash: str,
) -> str:
    return content_hash(
        {
            "request_id": request_id,
            "group": group,
            "contact": contact,
            "text_sha256": content_hash(final_text),
            "mention": bool(mention),
            "attachment_hashes": list(attachment_hashes),
            "scope_version": scope_version,
            "scope_hash": scope_hash,
        }
    )


class SupplierApprovalGate:
    """Persist, bind, invalidate, and verify per-message human supplier approvals."""

    def __init__(self, *, runtime_dir: str | Path) -> None:
        self.gate_dir = ensure_private_dir(Path(runtime_dir) / "approval_gate")
        self.state_path = self.gate_dir / "proposals.json"

    def _load(self) -> dict[str, Any]:
        return read_json(self.state_path, {"schema_version": 1, "proposals": {}})

    def _save(self, data: dict[str, Any]) -> None:
        atomic_json_write(self.state_path, data)

    def create_proposal(
        self,
        *,
        proposal_id: str,
        scope: DraftScope,
        contact: str,
        final_text: str,
        mention: bool,
        factual_review_passed: bool,
        attachment_hashes: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        if factual_review_passed is not True:
            raise ApprovalGateError("independent_factual_review_required_before_approval")
        if contact not in scope.verified_contacts:
            raise ApprovalGateError("contact_outside_verified_scope")
        if not final_text.strip():
            raise ApprovalGateError("empty_supplier_draft_rejected")

        scope_hash = scope.scope_hash()
        fp = compute_approval_fingerprint(
            request_id=scope.request_id,
            group=scope.group,
            contact=contact,
            final_text=final_text,
            mention=mention,
            attachment_hashes=attachment_hashes,
            scope_version=scope.scope_version,
            scope_hash=scope_hash,
        )
        data = self._load()
        proposal = {
            "proposal_id": proposal_id,
            "request_id": scope.request_id,
            "group": scope.group,
            "contact": contact,
            "final_text": final_text,
            "text_sha256": content_hash(final_text),
            "mention": bool(mention),
            "attachment_hashes": list(attachment_hashes),
            "scope_version": scope.scope_version,
            "scope_hash": scope_hash,
            "fingerprint": fp,
            "factual_review_passed": True,
            "status": "awaiting_owner_approval",
            "approval": None,
            "created_at": stamp(),
            "updated_at": stamp(),
        }
        data["proposals"][proposal_id] = proposal
        self._save(data)
        return proposal

    def supersede_proposal(self, proposal_id: str, *, reason: str) -> dict[str, Any]:
        """Retire an old draft immediately when owner requests edits; cannot be resurrected."""
        data = self._load()
        prop = data["proposals"].get(proposal_id)
        if prop is None:
            raise ApprovalGateError(f"proposal_not_found:{proposal_id}")
        prop["status"] = "superseded"
        prop["superseded_reason"] = reason
        prop["approval"] = None
        prop["updated_at"] = stamp()
        self._save(data)
        return prop

    def record_human_approval(
        self,
        *,
        proposal_id: str,
        approver_id: str,
        expected_owner_id: str,
        approval_message_id: str,
        expected_fingerprint: str,
    ) -> dict[str, Any]:
        """Bind explicit per-message owner approval to exact proposal fingerprint."""
        if approver_id != expected_owner_id:
            raise ApprovalGateError("unauthorized_approver")
        data = self._load()
        prop = data["proposals"].get(proposal_id)
        if prop is None:
            raise ApprovalGateError(f"proposal_not_found:{proposal_id}")
        if prop["status"] != "awaiting_owner_approval":
            raise ApprovalGateError(f"proposal_not_approvable:{prop['status']}")
        if prop["fingerprint"] != expected_fingerprint:
            raise ApprovalGateError("approval_fingerprint_mismatch")

        prop["status"] = "approved"
        prop["approval"] = {
            "approver_id": approver_id,
            "approval_message_id": approval_message_id,
            "fingerprint": expected_fingerprint,
            "approved_at": stamp(),
        }
        prop["updated_at"] = stamp()
        self._save(data)
        return prop

    def verify_for_dispatch(
        self,
        *,
        proposal_id: str,
        live_scope: DraftScope,
        final_text: str,
        contact: str,
        mention: bool,
        attachment_hashes: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Fail-closed verification immediately prior to dispatch. Any drift invalidates approval."""
        data = self._load()
        prop = data["proposals"].get(proposal_id)
        if prop is None:
            raise ApprovalGateError(f"proposal_not_found:{proposal_id}")
        if prop["status"] != "approved" or not prop.get("approval"):
            raise ApprovalGateError(f"missing_valid_human_approval:{prop['status']}")
        if contact not in live_scope.verified_contacts:
            raise ApprovalGateError("contact_no_longer_in_verified_scope")

        live_fp = compute_approval_fingerprint(
            request_id=live_scope.request_id,
            group=live_scope.group,
            contact=contact,
            final_text=final_text,
            mention=mention,
            attachment_hashes=attachment_hashes,
            scope_version=live_scope.scope_version,
            scope_hash=live_scope.scope_hash(),
        )
        if live_fp != prop["fingerprint"] or live_fp != prop["approval"]["fingerprint"]:
            raise ApprovalGateError("approval_invalidated_by_content_or_scope_change")
        return prop

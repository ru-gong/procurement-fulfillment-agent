"""Stage 4: Human-in-the-loop supplier draft review, fingerprint approval, pre-send check, and unknown-result fuse."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from pfa.adapters.im_gateway.base import GatewayError, GatewayUncertainError, IMGatewayAdapter
from pfa.adapters.llm.base import LLMProvider, load_schema
from pfa.bridge.approval_gate import ApprovalGateError, DraftScope, SupplierApprovalGate
from pfa.bridge.outbox import InternalOutbox
from pfa.core.calendar_utils import stamp
from pfa.core.rules import should_mention_contact_today
from pfa.core.security import IdentityPolicy, atomic_json_write, ensure_private_dir, read_json


class DispatchError(RuntimeError):
    """Raised on dispatch safety guard violations."""


class SupplierDispatchEngine:
    """Execute strictly human-approved supplier messages with pre-send recheck and unknown-result fuse."""

    def __init__(
        self,
        *,
        runtime_dir: str | Path,
        timezone: str,
        identity: IdentityPolicy,
        llm: LLMProvider,
        gateway: IMGatewayAdapter,
        approval_gate: SupplierApprovalGate,
        internal_outbox: InternalOutbox,
    ) -> None:
        self.dispatch_dir = ensure_private_dir(Path(runtime_dir) / "supplier_dispatch")
        self.state_path = self.dispatch_dir / "state.json"
        self.timezone = timezone
        self.identity = identity
        self.llm = llm
        self.gateway = gateway
        self.approval_gate = approval_gate
        self.internal_outbox = internal_outbox
        self._review_schema = load_schema("supplier_feedback_review")
        self._presend_schema = load_schema("supplier_dispatch_review")

    def _load_state(self) -> dict[str, Any]:
        return read_json(self.state_path, {"schema_version": 1, "works": {}, "verified_sends": []})

    def _save_state(self, state: dict[str, Any]) -> None:
        atomic_json_write(self.state_path, state)

    def verified_sends(self) -> list[dict[str, Any]]:
        return list(self._load_state().get("verified_sends") or [])

    def prepare_for_owner_approval(
        self,
        *,
        proposal_id: str,
        scope: DraftScope,
        contact: str,
        draft_text: str,
        business_brief: str,
        attachment_hashes: tuple[str, ...] = (),
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Run independent factual review, compute daily @ policy, bind fingerprint, and notify owner."""
        review = self.llm.complete_json(
            task_name="supplier_feedback_review",
            system_prompt=(
                "Perform independent factual verification of the proposed supplier message against "
                "verified order scope. Do not invent dates, quantities, or accept commercial concessions."
            ),
            context={
                "request_id": scope.request_id,
                "group": scope.group,
                "contact": contact,
                "draft_text": draft_text,
                "business_brief": business_brief,
            },
            schema=self._review_schema,
        )
        if not review.get("approved"):
            return {"status": "factual_review_rejected", "review": review}

        final_text = review["final_text"]
        mention_today = should_mention_contact_today(
            self.verified_sends(),
            group=scope.group,
            contact=contact,
            now=now or stamp(),
            tz=self.timezone,
        )
        proposal = self.approval_gate.create_proposal(
            proposal_id=proposal_id,
            scope=scope,
            contact=contact,
            final_text=final_text,
            mention=mention_today,
            factual_review_passed=True,
            attachment_hashes=attachment_hashes,
        )
        owner_body = (
            f"【供应商待批消息 | {proposal_id}】\n"
            f"{business_brief}\n"
            f"- 目标群：{scope.group}\n"
            f"- 对接人：{contact}（本轮是否@：{'是' if mention_today else '否，当日已联系'}）\n"
            f"- 拟发原话：{final_text}\n"
            f"- 指纹：{proposal['fingerprint'][:16]}"
        )
        notice = self.internal_outbox.send_and_verify(
            dedup_key=f"approval_req:{proposal_id}",
            purpose="supplier_approval_request",
            recipient_id=self.identity.owner_id,
            chat_id=self.identity.owner_chat_id,
            body=owner_body,
            payload={"proposal_id": proposal_id, "fingerprint": proposal["fingerprint"]},
        )
        return {"status": "awaiting_owner_approval", "proposal": proposal, "notice": notice}

    def revise_proposal(
        self,
        *,
        old_proposal_id: str,
        new_proposal_id: str,
        scope: DraftScope,
        contact: str,
        revised_text: str,
        business_brief: str,
        reason: str = "owner_requested_revision",
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Retire old draft immediately upon owner edit feedback and create a newly bound proposal."""
        retired = self.approval_gate.supersede_proposal(old_proposal_id, reason=reason)
        prepared = self.prepare_for_owner_approval(
            proposal_id=new_proposal_id,
            scope=scope,
            contact=contact,
            draft_text=revised_text,
            business_brief=business_brief,
            now=now,
        )
        return {"retired_proposal": retired, "new_proposal_result": prepared}

    def execute_approved_dispatch(
        self,
        *,
        proposal_id: str,
        live_scope: DraftScope,
        final_text: str,
        contact: str,
        mention: bool,
        attachment_hashes: tuple[str, ...] = (),
        messages_at_approval: list[dict[str, Any]] | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Verify live fingerprint -> check attachments -> fresh pre-send read -> claim -> send -> readback."""
        # 1. Fail closed on attachment-bearing messages (text-only daemon transport).
        if attachment_hashes:
            return {
                "ok": False,
                "phase": "held_attachments_unsupported",
                "reason": "text_only_transport_never_drops_attachments",
            }

        # 2. Check existing dispatch work record: NEVER retry uncertain or already-sent work.
        state = self._load_state()
        work = state["works"].get(proposal_id)
        if work is not None:
            phase = work.get("phase")
            if phase in {"sending", "uncertain"}:
                raise DispatchError("uncertain_send_requires_readback_never_resend")
            if phase == "verified_sent":
                return {"ok": True, "phase": "verified_sent", "deduplicated": True, "work": work}

        # 3. Verify cryptographic human approval against live scope.
        proposal = self.approval_gate.verify_for_dispatch(
            proposal_id=proposal_id,
            live_scope=live_scope,
            final_text=final_text,
            contact=contact,
            mention=mention,
            attachment_hashes=attachment_hashes,
        )

        # 4. Pre-send fresh group read & continuity review.
        read_job_id = self.gateway.submit_read(group=live_scope.group, limit=10)
        read_job = self.gateway.poll_job(read_job_id)
        if read_job.get("status") != "completed":
            return {"ok": False, "phase": "presend_read_incomplete", "read_job_id": read_job_id}
        live_msgs = list((read_job.get("result") or {}).get("messages") or [])
        prior_ids = {m.get("id") for m in (messages_at_approval or []) if m.get("id")}
        fresh_since = [m for m in live_msgs if m.get("id") not in prior_ids] if prior_ids else []

        presend = self.llm.complete_json(
            task_name="supplier_dispatch_review",
            system_prompt="Verify whether newly arrived supplier messages invalidate the approved draft before sending.",
            context={
                "proposal_id": proposal_id,
                "approved_text": final_text,
                "fresh_messages_since_approval": fresh_since,
            },
            schema=self._presend_schema,
        )
        if presend["decision"] != "send_approved":
            state["works"][proposal_id] = {
                "proposal_id": proposal_id,
                "phase": "halted_presend_context_changed",
                "presend_review": presend,
                "updated_at": stamp(),
            }
            self._save_state(state)
            return {"ok": False, "phase": "halted_presend_context_changed", "presend_review": presend}

        # 5. Persist cross-boundary claim marker BEFORE calling external send API.
        state["works"][proposal_id] = {
            "proposal_id": proposal_id,
            "group": live_scope.group,
            "contact": contact,
            "fingerprint": proposal["fingerprint"],
            "phase": "sending",
            "claimed_at": stamp(),
            "updated_at": stamp(),
        }
        self._save_state(state)

        # 6. Execute external send with strict unknown-result fuse.
        try:
            send_receipt = self.gateway.send_message(
                group=live_scope.group,
                text=final_text,
                mention_contact=contact if mention else None,
                approval_fingerprint=proposal["fingerprint"],
            )
        except GatewayUncertainError as exc:
            state["works"][proposal_id]["phase"] = "uncertain"
            state["works"][proposal_id]["error"] = str(exc)
            state["works"][proposal_id]["updated_at"] = stamp()
            self._save_state(state)
            self.internal_outbox.send_and_verify(
                dedup_key=f"dispatch_uncertain:{proposal_id}",
                purpose="dispatch_uncertain_alert",
                recipient_id=self.identity.owner_id,
                chat_id=self.identity.owner_chat_id,
                body=f"【发送结果待核对 | {proposal_id}】目标群 {live_scope.group} 发送超时/结果不明，已自动熔断且不会重发，请核对回读。",
            )
            return {"ok": False, "phase": "uncertain", "error": str(exc)}
        except GatewayError as exc:
            state["works"][proposal_id]["phase"] = "rejected_before_send"
            state["works"][proposal_id]["error"] = str(exc)
            state["works"][proposal_id]["updated_at"] = stamp()
            self._save_state(state)
            return {"ok": False, "phase": "rejected_before_send", "error": str(exc)}

        # 7. Strict post-send readback verification.
        readback = self.gateway.verify_readback(group=live_scope.group, expected_text=final_text)
        if readback.get("verified") is not True:
            state["works"][proposal_id]["phase"] = "uncertain"
            state["works"][proposal_id]["error"] = "postsend_readback_not_found"
            state["works"][proposal_id]["send_receipt"] = send_receipt
            state["works"][proposal_id]["updated_at"] = stamp()
            self._save_state(state)
            return {"ok": False, "phase": "uncertain", "error": "postsend_readback_not_found"}

        verified_record = {
            "proposal_id": proposal_id,
            "group": live_scope.group,
            "contact": contact,
            "mention": bool(mention),
            "status": "verified_sent",
            "sent_at": stamp(now, self.timezone) if now is not None else (send_receipt.get("sent_at") or stamp()),
            "readback": readback,
        }
        state["works"][proposal_id].update(
            phase="verified_sent",
            send_receipt=send_receipt,
            readback=readback,
            updated_at=stamp(),
        )
        state["verified_sends"].append(verified_record)
        self._save_state(state)

        self.internal_outbox.send_and_verify(
            dedup_key=f"dispatch_verified:{proposal_id}",
            purpose="dispatch_receipt",
            recipient_id=self.identity.owner_id,
            chat_id=self.identity.owner_chat_id,
            body=f"【已发送并回读确认 | {proposal_id}】已向 {live_scope.group}（{contact}）发送获批正文并完成群内回读。",
        )
        return {"ok": True, "phase": "verified_sent", "receipt": verified_record}

    def reconcile_uncertain_send(self, *, proposal_id: str, expected_text: str) -> dict[str, Any]:
        """Read-only reconciliation for an uncertain send; never resends."""
        state = self._load_state()
        work = state["works"].get(proposal_id)
        if not work or work.get("phase") != "uncertain":
            raise DispatchError("proposal_not_in_uncertain_state")
        readback = self.gateway.verify_readback(group=work["group"], expected_text=expected_text)
        if readback.get("verified") is True:
            work["phase"] = "verified_sent"
            work["readback"] = readback
            work["reconciled_at"] = stamp()
            state["verified_sends"].append(
                {
                    "proposal_id": proposal_id,
                    "group": work["group"],
                    "contact": work["contact"],
                    "status": "verified_sent",
                    "sent_at": work.get("claimed_at") or stamp(),
                    "readback": readback,
                }
            )
            self._save_state(state)
            return {"resolved": True, "phase": "verified_sent", "readback": readback}
        return {"resolved": False, "phase": "uncertain", "readback": readback}

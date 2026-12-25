"""Unit tests for fail-closed internal inbox, history reconciliation, routing, and approval gate."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pfa.bridge.approval_gate import ApprovalGateError, DraftScope, SupplierApprovalGate
from pfa.bridge.inbox import HistoryReconciler, InternalInboxReceiver
from pfa.bridge.routing import MultiOrderRouter
from pfa.core.security import IdentityPolicy
from pfa.core.store import CoordinatorStore


class BridgeAndGateTests(unittest.TestCase):
    def _identity(self) -> IdentityPolicy:
        return IdentityPolicy(
            app_id="cli_bot_app",
            profile="delivery-bot",
            bot_open_id="ou_bot",
            owner_id="ou_owner",
            owner_chat_id="oc_owner",
        )

    def test_inbox_fail_closed_and_history_late_watermark(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            receiver = InternalInboxReceiver(runtime_dir=Path(tmp) / "bridge", identity=self._identity())
            # Reject group chat, bot self-message, and unknown sender
            self.assertFalse(
                receiver.accept_event(
                    {"message_id": "m1", "sender_id": "ou_owner", "chat_id": "oc_grp", "chat_type": "group", "content": "hi"},
                    allowed_senders={"ou_owner"},
                )["accepted"]
            )
            self.assertFalse(
                receiver.accept_event(
                    {"message_id": "m2", "sender_id": "ou_bot", "sender_type": "bot", "chat_id": "oc_owner", "chat_type": "p2p", "content": "hi"},
                    allowed_senders={"ou_owner", "ou_bot"},
                )["accepted"]
            )
            ok = receiver.accept_event(
                {"message_id": "m3", "sender_id": "ou_owner", "chat_id": "oc_owner", "chat_type": "p2p", "content": "hello"},
                allowed_senders={"ou_owner"},
            )
            self.assertTrue(ok["accepted"] and not ok["duplicate"])
            # Duplicate same message_id with altered content MUST fail closed
            tampered = receiver.accept_event(
                {"message_id": "m3", "sender_id": "ou_owner", "chat_id": "oc_owner", "chat_type": "p2p", "content": "TAMPERED"},
                allowed_senders={"ou_owner"},
            )
            self.assertFalse(tampered["accepted"])

            # History reconciler records late older message without regressing watermark
            reconciler = HistoryReconciler(runtime_dir=Path(tmp) / "bridge", receiver=receiver)
            pages = [
                {
                    "has_more": False,
                    "items": [
                        {"message_id": "m_new", "sender_id": "ou_owner", "chat_id": "oc_owner", "chat_type": "p2p", "content": "newer", "create_time": "2026-11-08T12:00:00+08:00"},
                        {"message_id": "m_old", "sender_id": "ou_owner", "chat_id": "oc_owner", "chat_type": "p2p", "content": "older", "create_time": "2026-11-08T10:00:00+08:00"},
                    ],
                }
            ]
            rec_res = reconciler.reconcile(fetch_page=lambda _: pages[0], allowed_senders={"ou_owner"})
            self.assertTrue(rec_res["caught_up"])
            self.assertEqual(rec_res["late_messages"], 1)
            self.assertEqual(rec_res["watermark_at"], "2026-11-08T12:00:00+08:00")

    def test_multi_order_routing_ambiguity_and_owner_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ident = self._identity()
            with CoordinatorStore(Path(tmp) / "coord.db") as store:
                store.upsert_application(
                    record_id="rec_a", request_id="REQ-A", fields={"group_name": "Group Alpha", "buyer_id": "ou_buyer"},
                    creator_id="ou_owner", authorized=True, authorization_meta={},
                )
                store.upsert_application(
                    record_id="rec_b", request_id="REQ-B", fields={"group_name": "Group Beta", "buyer_id": "ou_buyer"},
                    creator_id="ou_owner", authorized=True, authorization_meta={},
                )
                router = MultiOrderRouter(store=store, identity=ident)

                # Unqualified message from buyer with 2 active apps -> MUST hold as ambiguous, never guess!
                amb = router.route_message(
                    {"message_id": "om_1", "sender_id": "ou_buyer", "chat_id": "oc_buyer", "chat_type": "p2p", "content": "已付款"}
                )
                self.assertEqual(amb.outcome, "ambiguous")
                self.assertEqual(len(amb.candidates), 2)
                self.assertEqual(router.resolve_clarification(candidate_record_ids=amb.candidates, clarification_text="2"), "rec_b")

                # Explicit request_id routes directly
                direct = router.route_message(
                    {"message_id": "om_2", "sender_id": "ou_buyer", "chat_id": "oc_buyer", "chat_type": "p2p", "content": "REQ-A 明天发货"}
                )
                self.assertEqual(direct.outcome, "routed")
                self.assertEqual(direct.record_id, "rec_a")

                # Owner P2P control command works; buyer cannot invoke PAUSE
                buyer_pause = router.route_message(
                    {"message_id": "om_3", "sender_id": "ou_buyer", "chat_id": "oc_buyer", "chat_type": "p2p", "content": "PAUSE REQ-A"}
                )
                self.assertNotEqual(buyer_pause.outcome, "control_command")
                owner_pause = router.route_message(
                    {"message_id": "om_4", "sender_id": "ou_owner", "chat_id": "oc_owner", "chat_type": "p2p", "content": "暂停跟单 REQ-A"}
                )
                self.assertEqual(owner_pause.outcome, "control_command")
                self.assertEqual(owner_pause.control_command["action"], "pause")

    def test_supplier_approval_gate_fingerprint_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gate = SupplierApprovalGate(runtime_dir=tmp)
            scope = DraftScope("REQ-A", "Group Alpha", ("Alex",), "V1", "confirmed_V1")

            # Must fail without independent factual review
            with self.assertRaises(ApprovalGateError):
                gate.create_proposal(
                    proposal_id="P0", scope=scope, contact="Alex", final_text="hi", mention=True, factual_review_passed=False
                )

            prop = gate.create_proposal(
                proposal_id="P1", scope=scope, contact="Alex", final_text="收到，感谢。", mention=True, factual_review_passed=True
            )
            # Unauthorized approver rejected
            with self.assertRaises(ApprovalGateError):
                gate.record_human_approval(
                    proposal_id="P1", approver_id="ou_other", expected_owner_id="ou_owner",
                    approval_message_id="om_x", expected_fingerprint=prop["fingerprint"],
                )
            gate.record_human_approval(
                proposal_id="P1", approver_id="ou_owner", expected_owner_id="ou_owner",
                approval_message_id="om_ok", expected_fingerprint=prop["fingerprint"],
            )
            # Valid verification succeeds
            gate.verify_for_dispatch(proposal_id="P1", live_scope=scope, final_text="收到，感谢。", contact="Alex", mention=True)

            # ANY mutation (text, mention flag, attachment hash, or scope version) invalidates approval!
            with self.assertRaises(ApprovalGateError):
                gate.verify_for_dispatch(proposal_id="P1", live_scope=scope, final_text="收到，感谢！", contact="Alex", mention=True)
            with self.assertRaises(ApprovalGateError):
                gate.verify_for_dispatch(proposal_id="P1", live_scope=scope, final_text="收到，感谢。", contact="Alex", mention=False)
            scope_v2 = DraftScope("REQ-A", "Group Alpha", ("Alex",), "V2", "confirmed_V2")
            with self.assertRaises(ApprovalGateError):
                gate.verify_for_dispatch(proposal_id="P1", live_scope=scope_v2, final_text="收到，感谢。", contact="Alex", mention=True)

            # Superseded proposal cannot be approved or dispatched
            gate.supersede_proposal("P1", reason="owner_edit")
            with self.assertRaises(ApprovalGateError):
                gate.verify_for_dispatch(proposal_id="P1", live_scope=scope, final_text="收到，感谢。", contact="Alex", mention=True)


if __name__ == "__main__":
    unittest.main()

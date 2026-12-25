"""End-to-end safety regression tests for intake, dispatch fuse, R&D closeout, escalation, and reporting."""
from __future__ import annotations

from datetime import datetime
import tempfile
import unittest
from zoneinfo import ZoneInfo

from pfa.bridge.approval_gate import DraftScope
from pfa.coordinator.dispatch import DispatchError
from pfa.coordinator.engine import FulfillmentCoordinator
from pfa.coordinator.receipt_closeout import ReceiptCloseoutError
from pfa.coordinator.reporting import ReportingError
from pfa.core.config import default_mock_config
from pfa.core.rules import SEVEN_READINESS_CHECKS
from pfa.core.store import CoordinationError

TZ = ZoneInfo("Asia/Shanghai")


class CoordinatorE2EGuardTests(unittest.TestCase):
    def test_intake_guards_llm_readiness_and_activation_proofs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with FulfillmentCoordinator(default_mock_config(tmp)) as coord:
                rec = coord.ledger.create_record(
                    "intake",
                    {
                        coord.ledger.map_field("intake", "group_name"): "Vendor-X Group",
                        coord.ledger.map_field("intake", "buyer"): "ou_buyer",
                        coord.ledger.map_field("intake", "scope"): "PART-1 100pcs",
                    },
                    created_by="ou_owner_alice",
                )
                coord.intake.discover_applications()
                rid = rec["record_id"]
                coord.intake.begin_handoff(rid, group_key="grp_x", buyer_chat_id="oc_buyer")
                coord.intake.publish_handoff_summary(rid, summary="Vendor-X PART-1 100pcs", version="V1")

                # LLM cannot self-populate readiness checks
                with self.assertRaises(CoordinationError):
                    coord.intake.record_readiness_check(
                        rid, check_name="batch_identity_verified", verified=True, source_ref="x", actor="llm"
                    )

                # Plain '好的' never confirms summary
                ack = coord.intake.process_buyer_confirmation(rid, sender_id="ou_buyer", message_id="m1", text="好的")
                self.assertFalse(ack["confirmed"])

                # Wrong version rejected
                stale = coord.intake.process_buyer_confirmation(rid, sender_id="ou_buyer", message_id="m2", text="确认交接 V0")
                self.assertFalse(stale["confirmed"])

                # Complete 7 checks + valid confirmation -> activating
                for chk in SEVEN_READINESS_CHECKS:
                    coord.intake.record_readiness_check(rid, check_name=chk, verified=True, source_ref="verified")
                ok = coord.intake.process_buyer_confirmation(rid, sender_id="ou_buyer", message_id="m3", text="确认交接 V1")
                self.assertTrue(ok["confirmed"] and ok["ready_to_activate"])

                # Partial activation proofs MUST fail closed
                with self.assertRaises(CoordinationError):
                    coord.intake.complete_activation(
                        rid, subscription_ok=True, first_read_aligned=False, ledger_readback_ok=True, state_persisted=True
                    )
                done = coord.intake.complete_activation(
                    rid, subscription_ok=True, first_read_aligned=True, ledger_readback_ok=True, state_persisted=True
                )
                self.assertEqual(done["state"], "tracking")

                # Pause & resume via owner control
                p = coord.apply_owner_control(action="pause", request_id=done["request_id"], actor_id="ou_owner_alice")
                self.assertTrue(p["applied"] and p["state"] == "paused")
                r = coord.apply_owner_control(action="resume", request_id=done["request_id"], actor_id="ou_owner_alice")
                self.assertTrue(r["applied"] and r["state"] == "tracking")

    def test_dispatch_presend_stale_halt_attachments_and_unknown_fuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with FulfillmentCoordinator(default_mock_config(tmp)) as coord:
                group = "Vendor-Y Group"
                coord.gateway.seed_group(group, [{"id": "m1", "type": "text", "sender": "Leo", "text": "在安排中"}])
                scope = DraftScope("REQ-Y", group, ("Leo",), "V1", "ref")

                # 1. Attachment-bearing dispatch is held (never drops attachments silently)
                att_res = coord.dispatch.execute_approved_dispatch(
                    proposal_id="P_ATT",
                    live_scope=scope,
                    final_text="附件已发",
                    contact="Leo",
                    mention=True,
                    attachment_hashes=("a" * 64,),
                )
                self.assertEqual(att_res["phase"], "held_attachments_unsupported")

                # 2. Pre-send fresh message invalidating draft halts dispatch safely
                prep = coord.dispatch.prepare_for_owner_approval(
                    proposal_id="P_STALE", scope=scope, contact="Leo", draft_text="请问发货单号？", business_brief="brief"
                )
                fp = prep["proposal"]["fingerprint"]
                coord.approval_gate.record_human_approval(
                    proposal_id="P_STALE", approver_id="ou_owner_alice", expected_owner_id="ou_owner_alice",
                    approval_message_id="om_a", expected_fingerprint=fp,
                )
                # Supplier posts tracking number BEFORE send executes!
                coord.gateway.push_supplier_message(group, "Leo", "已发货，单号 SF999888", msg_id="m2")
                halted = coord.dispatch.execute_approved_dispatch(
                    proposal_id="P_STALE",
                    live_scope=scope,
                    final_text=prep["proposal"]["final_text"],
                    contact="Leo",
                    mention=prep["proposal"]["mention"],
                    messages_at_approval=[{"id": "m1"}],
                )
                self.assertFalse(halted["ok"])
                self.assertEqual(halted["phase"], "halted_presend_context_changed")

                # 3. Unknown timeout freezes at uncertain and strictly blocks duplicate send
                prep2 = coord.dispatch.prepare_for_owner_approval(
                    proposal_id="P_UNC", scope=scope, contact="Leo", draft_text="收到单号，谢谢。", business_brief="brief"
                )
                coord.approval_gate.record_human_approval(
                    proposal_id="P_UNC", approver_id="ou_owner_alice", expected_owner_id="ou_owner_alice",
                    approval_message_id="om_b", expected_fingerprint=prep2["proposal"]["fingerprint"],
                )
                coord.gateway.next_send_fault = "uncertain_timeout"
                unc = coord.dispatch.execute_approved_dispatch(
                    proposal_id="P_UNC",
                    live_scope=scope,
                    final_text=prep2["proposal"]["final_text"],
                    contact="Leo",
                    mention=prep2["proposal"]["mention"],
                )
                self.assertEqual(unc["phase"], "uncertain")
                with self.assertRaises(DispatchError):
                    coord.dispatch.execute_approved_dispatch(
                        proposal_id="P_UNC",
                        live_scope=scope,
                        final_text=prep2["proposal"]["final_text"],
                        contact="Leo",
                        mention=prep2["proposal"]["mention"],
                    )
                rec = coord.dispatch.reconcile_uncertain_send(
                    proposal_id="P_UNC", expected_text=prep2["proposal"]["final_text"]
                )
                self.assertTrue(rec["resolved"])

    def test_rd_receipt_closeout_auth_multibatch_and_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with FulfillmentCoordinator(default_mock_config(tmp)) as coord:
                # Set up two batches in tracking state
                rids = []
                for idx in (1, 2):
                    rec = coord.ledger.create_record("intake", {"External Group Name": f"G{idx}", "Buyer": "ou_b"}, created_by="ou_owner_alice")
                    main = coord.ledger.create_record("main", {"Supplier": f"S{idx}", "Part / Model": f"P{idx}", "Batch Quantity": 10})
                    coord.intake.discover_applications()
                    rid = rec["record_id"]
                    coord.intake.begin_handoff(rid, group_key=f"g{idx}", buyer_chat_id="oc_b")
                    coord.intake.publish_handoff_summary(rid, summary=f"sum{idx}", version="V1")
                    for chk in SEVEN_READINESS_CHECKS:
                        coord.intake.record_readiness_check(rid, check_name=chk, verified=True, source_ref="ok")
                    coord.intake.process_buyer_confirmation(rid, sender_id="ou_b", message_id=f"mc{idx}", text="CONFIRM HANDOFF V1")
                    coord.intake.complete_activation(rid, subscription_ok=True, first_read_aligned=True, ledger_readback_ok=True, state_persisted=True)
                    coord.receipt_closeout.mark_supplier_phase_complete(
                        record_id=rid,
                        main_record_id=main["record_id"],
                        shipping_state="all_carrier_signed",
                        shipped_quantity=10,
                        expected_quantity=10,
                        event_at=datetime(2026, 11, 9, 9, 0, tzinfo=TZ),
                        source_ref="sf_signed",
                        authorized_rd_open_ids=["ou_rd_1"],
                    )
                    rids.append(rid)

                # Unauthorized R&D contact rejected
                with self.assertRaises(ReceiptCloseoutError):
                    coord.receipt_closeout.send_due_rd_inquiry(
                        record_id=rids[0], rd_open_id="ou_unauthorized_rd", part_label="P1",
                        now=datetime(2026, 11, 9, 10, 0, tzinfo=TZ),
                    )
                # Outside business hours (23:00) blocked
                night = coord.receipt_closeout.send_due_rd_inquiry(
                    record_id=rids[0], rd_open_id="ou_rd_1", part_label="P1",
                    now=datetime(2026, 11, 9, 23, 0, tzinfo=TZ),
                )
                self.assertFalse(night["sent"])
                self.assertEqual(night["reason"], "outside_business_hours")

                # Ask both during business hours
                for idx, rid in enumerate(rids, start=1):
                    sent = coord.receipt_closeout.send_due_rd_inquiry(
                        record_id=rid, rd_open_id="ou_rd_1", part_label=f"P{idx}",
                        now=datetime(2026, 11, 9, 10, 0, tzinfo=TZ),
                    )
                    self.assertTrue(sent["sent"])

                # Vague "收到消息" must NOT close either batch
                vague = coord.receipt_closeout.process_rd_reply(rd_open_id="ou_rd_1", message_id="rm0", reply_text="收到消息")
                self.assertEqual(vague["closed_record_ids"], [])
                self.assertTrue(vague["needs_clarification"])

                # Contextual multi-batch reply closes BOTH asked batches
                closed = coord.receipt_closeout.process_rd_reply(
                    rd_open_id="ou_rd_1", message_id="rm1", reply_text="收到了，都没问题"
                )
                self.assertEqual(set(closed["closed_record_ids"]), set(rids))
                for rid in rids:
                    self.assertEqual(coord.store.get_application(rid)["state"], "completed")

    def test_escalation_tiers_silent_stall_and_morning_report_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with FulfillmentCoordinator(default_mock_config(tmp)) as coord:
                start = datetime(2026, 11, 9, 8, 0, tzinfo=TZ)
                # 1h -> level 0 (no notify)
                e0 = coord.escalation.evaluate_blockage(scope_key="g1", started_at=start, reason="gap", now=datetime(2026, 11, 9, 9, 0, tzinfo=TZ))
                self.assertEqual((e0["level"], e0["notify"]), (0, False))
                # 2h -> level 1 (notify once)
                e1 = coord.escalation.evaluate_blockage(scope_key="g1", started_at=start, reason="gap", now=datetime(2026, 11, 9, 10, 5, tzinfo=TZ))
                self.assertEqual((e1["level"], e1["notify"]), (1, True))
                # Same level 1 later -> deduplicated (no spam)
                e1_dup = coord.escalation.evaluate_blockage(scope_key="g1", started_at=start, reason="gap", now=datetime(2026, 11, 9, 12, 0, tzinfo=TZ))
                self.assertEqual((e1_dup["level"], e1_dup["notify"]), (1, False))
                # 24h -> level 2 escalation
                e2 = coord.escalation.evaluate_blockage(scope_key="g1", started_at=start, reason="gap", now=datetime(2026, 11, 10, 8, 30, tzinfo=TZ))
                self.assertEqual((e2["level"], e2["notify"]), (2, True))

                # Silent stall requires >75m grace AND >=5m steady observation
                s1 = coord.escalation.check_silent_stall(
                    scope_key="g1",
                    last_poll_attempt_at=datetime(2026, 11, 10, 8, 0, tzinfo=TZ),
                    process_contract_verified=True,
                    now=datetime(2026, 11, 10, 9, 20, tzinfo=TZ),
                )
                self.assertFalse(s1["stalled"])
                s2 = coord.escalation.check_silent_stall(
                    scope_key="g1",
                    last_poll_attempt_at=datetime(2026, 11, 10, 8, 0, tzinfo=TZ),
                    process_contract_verified=True,
                    now=datetime(2026, 11, 10, 9, 26, tzinfo=TZ),
                )
                self.assertTrue(s2["stalled"])

                # Incomplete 5-point recovery rejected
                bad_rec = coord.escalation.mark_recovered(
                    scope_key="g1",
                    verification={"read": True, "analyze": True, "ledger_write": True, "readback": False, "consume": True},
                )
                self.assertFalse(bad_rec["recovered"])

                # Morning report rejects recovery claim lacking 5 proofs
                with self.assertRaises(ReportingError):
                    coord.reporting.write_nightly_report(
                        report_date="2026-11-10",
                        changes=[{
                            "kind": "business_result",
                            "recovery": True,
                            "text": "恢复",
                            "impact": "可同步",
                            "next_action": "继续监控",
                            "verification": {"read": True, "analyze": True, "ledger_write": True, "readback": False, "consume": True},
                        }],
                        open_items=[],
                        confirmations=[],
                    )

                # Technical-only nightly report yields no_change -> silent morning!
                coord.reporting.write_nightly_report(
                    report_date="2026-11-11",
                    changes=[{"kind": "technical", "text": "Updated unit tests"}],
                    open_items=[],
                    confirmations=[],
                )
                silent = coord.reporting.compose_morning_brief(
                    report_date="2026-11-11", now=datetime(2026, 11, 11, 9, 45, tzinfo=TZ)
                )
                self.assertEqual(silent["status"], "no_change")
                self.assertFalse(silent["should_send"])


if __name__ == "__main__":
    unittest.main()

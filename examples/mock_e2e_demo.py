#!/usr/bin/env python3
"""Zero-config end-to-end demonstration of Procurement Fulfillment Agent (6-stage closed loop).

Uses 100% fictional entities (Acme Electronics, Vendor-Alpha, Vendor-Beta) and local mocks.
Run:
    PYTHONPATH=src python3 examples/mock_e2e_demo.py
"""
from __future__ import annotations

import json
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

from pfa.bridge.approval_gate import ApprovalGateError, DraftScope
from pfa.connector.alignment import BoundedWindowAligner
from pfa.connector.group_worker import BatchScope, GroupFanoutWorker
from pfa.coordinator.dispatch import DispatchError
from pfa.coordinator.engine import FulfillmentCoordinator
from pfa.core.config import default_mock_config
from pfa.core.rules import SEVEN_READINESS_CHECKS, compute_arrival_target_gap

TZ = ZoneInfo("Asia/Shanghai")


def banner(title: str) -> None:
    print(f"\n{'=' * 72}\n  {title}\n{'=' * 72}")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="pfa_demo_") as tmp:
        cfg = default_mock_config(tmp)
        with FulfillmentCoordinator(cfg) as coord:
            # --- Stage 1: Intake Discovery & Trusted Submitter Authorization ---
            banner("Stage 1: Intake Discovery & Trusted Submitter Check")
            rec_alpha = coord.ledger.create_record(
                "intake",
                {
                    coord.ledger.map_field("intake", "group_name"): "Acme & Vendor-Alpha Delivery Group",
                    coord.ledger.map_field("intake", "buyer"): "ou_buyer_bob",
                    coord.ledger.map_field("intake", "rd_requesters"): ["ou_rd_carol"],
                    coord.ledger.map_field("intake", "scope"): "PART-CNC-101 Aluminum Bracket 50pcs",
                    coord.ledger.map_field("intake", "target_arrival"): "2026-11-10",
                },
                created_by="ou_owner_alice",
            )
            rec_unauth = coord.ledger.create_record(
                "intake",
                {
                    coord.ledger.map_field("intake", "group_name"): "Unverified Group",
                    coord.ledger.map_field("intake", "buyer"): "ou_buyer_bob",
                    coord.ledger.map_field("intake", "scope"): "Unverified Order",
                },
                created_by="ou_random_guest",
            )
            discovered = coord.intake.discover_applications()
            for app in discovered:
                print(f"  - {app['request_id']} | authorized={app['authorized']} | state={app['state']}")

            alpha_id = rec_alpha["record_id"]
            alpha_app = coord.store.get_application(alpha_id)
            assert alpha_app is not None
            assert coord.store.get_application(rec_unauth["record_id"])["state"] == "pending_authorization"

            # --- Stage 2: Internal Handoff, Versioned Confirmation & 7-Point Readiness ---
            banner("Stage 2: Internal Handoff, 7-Point Readiness & Activation")
            coord.intake.begin_handoff(alpha_id, group_key="grp_vendor_alpha", buyer_chat_id="oc_buyer_bob")
            coord.intake.publish_handoff_summary(
                alpha_id,
                summary="Vendor-Alpha | PART-CNC-101 x50 | Target arrival 2026-11-10 | Contact: Alex (Vendor-Alpha)",
                version="V1",
            )
            plain_ack = coord.intake.process_buyer_confirmation(
                alpha_id, sender_id="ou_buyer_bob", message_id="om_b1", text="收到"
            )
            print(f"  - Plain '收到' confirmation accepted? {plain_ack['confirmed']} ({plain_ack['reason']})")

            for check_name in SEVEN_READINESS_CHECKS:
                coord.intake.record_readiness_check(
                    alpha_id, check_name=check_name, verified=True, source_ref="demo_verified_source"
                )
            confirmed = coord.intake.process_buyer_confirmation(
                alpha_id, sender_id="ou_buyer_bob", message_id="om_b2", text="CONFIRM HANDOFF V1"
            )
            print(f"  - Explicit 'CONFIRM HANDOFF V1' confirmed? {confirmed['confirmed']} -> state={confirmed['application']['state']}")

            activated = coord.intake.complete_activation(
                alpha_id,
                subscription_ok=True,
                first_read_aligned=True,
                ledger_readback_ok=True,
                state_persisted=True,
            )
            print(f"  - Activation complete (4/4 proofs) -> state={activated['state']}")

            # --- Stage 3: External Group Collection, Bounded OCR Alignment & Fan-out ---
            banner("Stage 3: External Group Sync, Bounded OCR Tolerance & Multi-Batch Fan-out")
            group_name = "Acme & Vendor-Alpha Delivery Group"
            main_rec = coord.ledger.create_record(
                "main",
                {
                    coord.ledger.map_field("main", "supplier"): "Vendor-Alpha",
                    coord.ledger.map_field("main", "model"): "PART-CNC-101",
                    coord.ledger.map_field("main", "quantity"): 50,
                    coord.ledger.map_field("main", "required_arrival"): "2026-11-10",
                },
            )
            coord.gateway.seed_group(
                group_name,
                [
                    {"id": "m1", "type": "text", "sender": "Alex", "text": "您好，PART-CNC-101图纸已确认，已安排CNC加工50pcs。"},
                    {"id": "m2", "type": "text", "sender": "me", "text": "收到，麻烦确认下预计表面处理和发货时间，我们目标11月10日到货。"},
                    {"id": "m3", "type": "text", "sender": "Alex", "text": "阳极氧化排在明天，预计11月8日安排发出，发出后给单号。"},
                ],
            )
            worker = GroupFanoutWorker(
                group=group_name,
                group_runtime_dir=cfg.runtime_dir / "groups" / "vendor_alpha",
                gateway=coord.gateway,
                ledger=coord.ledger,
                llm=coord.llm,
                batches=[
                    BatchScope(
                        batch_id="batch_cnc_01",
                        request_id=alpha_app["request_id"],
                        main_record_id=main_rec["record_id"],
                        supplier="Vendor-Alpha",
                        model="PART-CNC-101",
                        quantity=50,
                        required_arrival="2026-11-10",
                        contact_name="Alex",
                    )
                ],
                read_slot=coord.read_slot,
            )
            r1 = worker.run_once()
            print(f"  - Bootstrap sync: ok={r1['ok']} | batch_new={r1['batches'][0]['new_count']} | mode={r1['batches'][0]['alignment_mode']}")

            # Now enable benign OCR layout whitespace jitter and push one new message.
            coord.gateway.read_ocr_jitter = True
            coord.gateway.push_supplier_message(group_name, "Alex", "刚刚质检通过，今天下午16点打包发出50pcs。", msg_id="m4")
            r2 = worker.run_once()
            print(f"  - Incremental sync with OCR jitter: ok={r2['ok']} | batch_new={r2['batches'][0]['new_count']} | mode={r2['batches'][0]['alignment_mode']}")

            # Show that numeric token corruption ('5 0' vs '50') is strictly blocked!
            aligner = BoundedWindowAligner(known_contact_stems=("Alex",))
            corrupted = aligner.align(
                [{"type": "text", "sender": "Alex", "text": "已确认本批加工数量50件，11月8日发货。"}] * 3,
                [{"type": "text", "sender": "Alex", "text": "已确认本批加工数量5 0件，11月8日发货。"}] * 3,
            )
            print(f"  - OCR numeric spacing corruption ('50' vs '5 0') aligned? {corrupted['aligned']} ({corrupted['mode']})")

            # --- Stage 4: Approval Fingerprint Gate, Revision, Dispatch & Unknown-Result Fuse ---
            banner("Stage 4: Human Approval Gate, Daily @ Rule & Unknown-Result Fuse")
            scope = DraftScope(
                request_id=alpha_app["request_id"],
                group=group_name,
                verified_contacts=("Alex",),
                scope_version="V1",
                source_reference="buyer_confirmed_V1",
            )
            now_work = datetime(2026, 11, 8, 10, 30, tzinfo=TZ)
            p1 = coord.dispatch.prepare_for_owner_approval(
                proposal_id="PROP-001",
                scope=scope,
                contact="Alex",
                draft_text="收到，感谢同步。请发出后发一下快递单号。",
                business_brief="Vendor-Alpha PART-CNC-101 50pcs，预计今日16点发出。",
                now=now_work,
            )
            prop1 = p1["proposal"]
            print(f"  - Proposal PROP-001 prepared | first-contact @ today={prop1['mention']} | fp={prop1['fingerprint'][:12]}")

            # Approve PROP-001, then prove tampering with text invalidates fingerprint.
            coord.approval_gate.record_human_approval(
                proposal_id="PROP-001",
                approver_id="ou_owner_alice",
                expected_owner_id="ou_owner_alice",
                approval_message_id="om_owner_approve_1",
                expected_fingerprint=prop1["fingerprint"],
            )
            try:
                coord.approval_gate.verify_for_dispatch(
                    proposal_id="PROP-001",
                    live_scope=scope,
                    final_text="篡改后的文案（未批准）",
                    contact="Alex",
                    mention=prop1["mention"],
                )
            except ApprovalGateError as err:
                print(f"  - Tampered text blocked by cryptographic gate: {err}")

            # Execute verified send #1 (with @)
            assert prop1["mention"] is True
            sent1 = coord.dispatch.execute_approved_dispatch(
                proposal_id="PROP-001",
                live_scope=scope,
                final_text=prop1["final_text"],
                contact="Alex",
                mention=prop1["mention"],
                now=now_work,
            )
            assert sent1["ok"] is True and sent1["phase"] == "verified_sent"
            print(f"  - Dispatch #1 result: phase={sent1['phase']} | readback_verified={sent1['receipt']['readback']['verified']}")

            # Prepare send #2 same day -> should NOT repeat @, and simulate uncertain timeout!
            p2 = coord.dispatch.prepare_for_owner_approval(
                proposal_id="PROP-002",
                scope=scope,
                contact="Alex",
                draft_text="收到单号，感谢配合。",
                business_brief="同日二次确认回复。",
                now=datetime(2026, 11, 8, 16, 45, tzinfo=TZ),
            )
            prop2 = p2["proposal"]
            assert prop2["mention"] is False
            print(f"  - Proposal PROP-002 same-day @={prop2['mention']} (deduplicated within local day)")
            coord.approval_gate.record_human_approval(
                proposal_id="PROP-002",
                approver_id="ou_owner_alice",
                expected_owner_id="ou_owner_alice",
                approval_message_id="om_owner_approve_2",
                expected_fingerprint=prop2["fingerprint"],
            )
            coord.gateway.next_send_fault = "uncertain_timeout"
            sent2 = coord.dispatch.execute_approved_dispatch(
                proposal_id="PROP-002",
                live_scope=scope,
                final_text=prop2["final_text"],
                contact="Alex",
                mention=prop2["mention"],
            )
            print(f"  - Dispatch #2 simulated timeout -> phase={sent2['phase']} (frozen, no retry)")
            try:
                coord.dispatch.execute_approved_dispatch(
                    proposal_id="PROP-002",
                    live_scope=scope,
                    final_text=prop2["final_text"],
                    contact="Alex",
                    mention=prop2["mention"],
                )
            except DispatchError as err:
                print(f"  - Duplicate resend attempt strictly blocked: {err}")
            reconciled = coord.dispatch.reconcile_uncertain_send(
                proposal_id="PROP-002", expected_text=prop2["final_text"]
            )
            print(f"  - Read-only reconciliation found delivered message: resolved={reconciled['resolved']} -> {reconciled['phase']}")

            # --- Stage 5: Post-Shipment R&D Receipt Confirmation & Closeout ---
            banner("Stage 5: Carrier Signed -> Scoped R&D Receipt Confirmation & Closeout")
            coord.receipt_closeout.mark_supplier_phase_complete(
                record_id=alpha_id,
                main_record_id=main_rec["record_id"],
                shipping_state="all_carrier_signed",
                shipped_quantity=50,
                expected_quantity=50,
                event_at=datetime(2026, 11, 9, 10, 0, tzinfo=TZ),
                source_ref="carrier_waybill_SF0001_signed",
                authorized_rd_open_ids=["ou_rd_carol"],
            )
            inq = coord.receipt_closeout.send_due_rd_inquiry(
                record_id=alpha_id,
                rd_open_id="ou_rd_carol",
                part_label="PART-CNC-101 铝合金支架",
                now=datetime(2026, 11, 9, 10, 15, tzinfo=TZ),
            )
            print(f"  - R&D inquiry sent to authorized requester: sent={inq['sent']}")
            close_res = coord.receipt_closeout.process_rd_reply(
                rd_open_id="ou_rd_carol",
                message_id="om_rd_reply_1",
                reply_text="收到了，50件全齐，外观尺寸都没问题。",
            )
            final_app = coord.store.get_application(alpha_id)
            print(f"  - R&D confirmed -> closed={close_res['closed_record_ids']} | final state={final_app['state']}")

            # --- Stage 6: Escalation & Business-First Morning Reporting ---
            banner("Stage 6: 2h/24h Escalation, 5-Point Recovery & Business-First Morning Brief")
            esc = coord.escalation.evaluate_blockage(
                scope_key="grp_vendor_beta",
                started_at=datetime(2026, 11, 9, 8, 0, tzinfo=TZ),
                reason="remote_read_window_gap",
                now=datetime(2026, 11, 9, 10, 30, tzinfo=TZ),
            )
            print(f"  - 2.5h stall escalation -> level={esc['level']} | notify={esc['notify']} | action={esc['action']}")
            rec_ok = coord.escalation.mark_recovered(
                scope_key="grp_vendor_beta",
                verification={"read": True, "analyze": True, "ledger_write": True, "readback": True, "consume": True},
                now=datetime(2026, 11, 9, 11, 0, tzinfo=TZ),
            )
            print(f"  - 5-point recovery verified -> recovered={rec_ok['recovered']} | notify_once={rec_ok['notify_recovery_once']}")

            gap = compute_arrival_target_gap(
                required_arrival="2026-11-10",
                supplier_plan_date="2026-11-08",
                plan_node="dispatched",
                today=datetime(2026, 11, 9, tzinfo=TZ).date(),
            )
            print(f"  - Logistics node safety check (ship date vs arrival target): calculable={gap['calculable']} ({gap['note']})")

            coord.reporting.write_nightly_report(
                report_date="2026-11-10",
                changes=[
                    {"kind": "technical", "text": "Refactored unit test fixtures (hidden from morning brief)"},
                    {
                        "kind": "business_result",
                        "text": "Vendor-Alpha PART-CNC-101 50pcs 已由研发确认收齐无异常",
                        "impact": "本批交付跟单正式结案",
                        "next_action": "停止后续催交，保留入库与验收由对应环节推进",
                    },
                ],
                open_items=[],
                confirmations=[],
            )
            brief = coord.reporting.compose_morning_brief(
                report_date="2026-11-10",
                now=datetime(2026, 11, 10, 9, 35, tzinfo=TZ),
            )
            print(f"\n  Morning Brief Output (status={brief['status']}):\n{brief['body']}")

            banner("Demo Complete — All 6 Stages & Safety Guards Verified")


if __name__ == "__main__":
    main()

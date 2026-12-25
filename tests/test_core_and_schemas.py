"""Unit tests for core SQLite WAL store, baseline chain, security, calendar, schemas, and rules."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from pfa.adapters.llm.base import MockLLMProvider, SchemaValidationError, load_schema, validate_json_schema
from pfa.core.baseline import BaselineChain, BaselineConflictError
from pfa.core.calendar_utils import add_business_days, digest_due, in_morning_window, is_business_time, next_business_time
from pfa.core.config import load_config
from pfa.core.rules import (
    compute_arrival_target_gap,
    detect_protected_field_overwrite,
    should_chase_within_agreed_window,
    should_mention_contact_today,
    should_prepare_courtesy_reply,
    standard_part_delay_question,
)
from pfa.core.security import IdentityPolicy, SecurityError, load_secret_file
from pfa.core.store import CoordinationError, CoordinatorStore

TZ = ZoneInfo("Asia/Shanghai")


class CoreAndSchemaTests(unittest.TestCase):
    def test_store_lifecycle_tasks_outbox_and_digests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "runtime" / "coordinator.db"
            with CoordinatorStore(db_path) as store:
                # 1. Create application & verify input_hash bumps version and clears summary confirmation
                app = store.upsert_application(
                    record_id="rec_1",
                    request_id="REQ-001",
                    fields={"group_name": "Vendor-A", "buyer_id": "ou_b1", "scope": "50pcs"},
                    creator_id="ou_owner",
                    authorized=True,
                    authorization_meta={"ok": True},
                )
                self.assertEqual(app["state"], "intake_review")
                self.assertEqual(app["version"], 1)

                # Illegal jump directly to tracking is rejected
                with self.assertRaises(CoordinationError):
                    store.transition_state("rec_1", "tracking", reason="skip", actor="test")

                # Input change bumps version
                app2 = store.upsert_application(
                    record_id="rec_1",
                    request_id="REQ-001",
                    fields={"group_name": "Vendor-A", "buyer_id": "ou_b1", "scope": "60pcs"},
                    creator_id="ou_owner",
                    authorized=True,
                    authorization_meta={"ok": True},
                )
                self.assertEqual(app2["version"], 2)

                # Task queue lease & retry backoff
                created, task = store.enqueue_task(
                    dedup_key="t1", kind="sync", payload={"x": 1}, record_id="rec_1", max_attempts=2
                )
                self.assertTrue(created)
                claimed = store.claim_due_tasks()
                self.assertEqual(len(claimed), 1)
                self.assertEqual(store.fail_task(claimed[0]["id"], "net_err", retry_delay_seconds=0), "pending")
                claimed2 = store.claim_due_tasks()
                self.assertEqual(store.fail_task(claimed2[0]["id"], "net_err_2", retry_delay_seconds=0), "failed")

                # Outbox unknown-result freeze cannot be re-submitted
                _, ob = store.enqueue_outbox(
                    dedup_key="ob1", purpose="notice", recipient_id="ou_owner", body="hello", payload={}
                )
                store.mark_outbox_submitting(ob["id"])
                store.mark_outbox_uncertain(ob["id"], error="timeout")
                with self.assertRaises(CoordinationError):
                    store.mark_outbox_submitting(ob["id"])

                # Daily digest idempotency
                self.assertTrue(store.claim_daily_digest("2026-11-10"))
                self.assertFalse(store.claim_daily_digest("2026-11-10"))
                store.complete_daily_digest("2026-11-10", status="completed")
                self.assertEqual(store.last_completed_digest_date(), "2026-11-10")

    def test_baseline_chain_protects_manual_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chain = BaselineChain(Path(tmp) / "baseline.json", record_id="rec_1", app_id="cli_app")
            last_worker = {"summary": "v0", "status": "internal_handoff"}
            # Coordinator performs a verified write updating status -> baseline advances cleanly
            chain.append_verified_write(
                before_fields={"summary": "v0", "status": "internal_handoff"},
                after_fields={"summary": "v1", "status": "awaiting_summary_confirm"},
                updated_fields=["summary", "status"],
                verified_readback=True,
            )
            chain.verify_can_write(
                worker_last_written=last_worker,
                current_online_fields={"summary": "v1", "status": "awaiting_summary_confirm"},
                managed_keys=["summary", "status"],
            )
            # Manual human edit diverges -> raises BaselineConflictError!
            with self.assertRaises(BaselineConflictError):
                chain.verify_can_write(
                    worker_last_written=last_worker,
                    current_online_fields={"summary": "HUMAN EDITED SUMMARY", "status": "awaiting_summary_confirm"},
                    managed_keys=["summary", "status"],
                )

    def test_identity_policy_and_secret_file_hygiene(self) -> None:
        policy = IdentityPolicy(
            app_id="cli_good",
            profile="good-bot",
            bot_open_id="ou_bot",
            owner_id="ou_owner",
            owner_chat_id="oc_owner",
            forbidden_app_ids=("cli_legacy",),
            forbidden_profiles=("default",),
        )
        policy.verify_runtime_binding(app_id="cli_good", profile="good-bot", bot_open_id="ou_bot")
        with self.assertRaises(SecurityError):
            policy.verify_runtime_binding(app_id="cli_legacy", profile="good-bot")
        with self.assertRaises(SecurityError):
            policy.verify_runtime_binding(app_id="cli_good", profile="default")

        with tempfile.TemporaryDirectory() as tmp:
            sec = Path(tmp) / "api.key"
            sec.write_text("demo-token-123\n", encoding="utf-8")
            sec.chmod(0o644)
            with self.assertRaises(SecurityError):
                load_secret_file(sec)
            sec.chmod(0o600)
            self.assertEqual(load_secret_file(sec), "demo-token-123")
            link = Path(tmp) / "api_link.key"
            link.symlink_to(sec)
            with self.assertRaises(SecurityError):
                load_secret_file(link)

    def test_config_example_loads_cleanly(self) -> None:
        import os

        repo_root = Path(__file__).resolve().parents[1]
        prev = os.environ.get("PFA_RUNTIME_DIR")
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["PFA_RUNTIME_DIR"] = tmp
            try:
                cfg = load_config(repo_root / "config" / "config.example.json")
            finally:
                if prev is None:
                    os.environ.pop("PFA_RUNTIME_DIR", None)
                else:
                    os.environ["PFA_RUNTIME_DIR"] = prev
        self.assertTrue(cfg.policy.require_human_supplier_approval)
        self.assertFalse(cfg.policy.allow_auto_resend_on_unknown)

    def test_calendar_business_windows_and_digest_due(self) -> None:
        # Saturday 10:00 is outside business hours unless extra_workday
        sat = datetime(2026, 11, 7, 10, 0, tzinfo=TZ)
        self.assertFalse(is_business_time(sat, tz=TZ))
        self.assertTrue(is_business_time(sat, tz=TZ, extra_workdays=("2026-11-07",)))
        nxt = next_business_time(sat, tz=TZ)
        self.assertEqual(nxt, datetime(2026, 11, 9, 9, 30, tzinfo=TZ))
        plus_one = add_business_days(datetime(2026, 11, 6, 15, 0, tzinfo=TZ), 1, tz=TZ)
        self.assertEqual(plus_one, datetime(2026, 11, 9, 15, 0, tzinfo=TZ))

        # Activated Sunday 22:04 -> Sunday 21:00 digest must NOT back-fire
        self.assertIsNone(
            digest_due(
                datetime(2026, 11, 8, 22, 10, tzinfo=TZ),
                activated_at=datetime(2026, 11, 8, 22, 4, tzinfo=TZ),
                tz=TZ,
            )
        )
        due = digest_due(
            datetime(2026, 11, 9, 21, 5, tzinfo=TZ),
            activated_at=datetime(2026, 11, 8, 22, 4, tzinfo=TZ),
            tz=TZ,
        )
        self.assertIsNotNone(due)
        self.assertEqual(due["date"], "2026-11-09")
        self.assertTrue(in_morning_window(datetime(2026, 11, 9, 9, 30, tzinfo=TZ), tz=TZ))
        self.assertFalse(in_morning_window(datetime(2026, 11, 9, 12, 5, tzinfo=TZ), tz=TZ))

    def test_all_nine_schemas_and_validator_fail_closed(self) -> None:
        mock = MockLLMProvider()
        schema_tasks = [
            ("group_analysis", {"new_messages": [{"id": "m1", "text": "预计明天发货"}]}),
            ("handoff_analysis", {"message_id": "om1", "message_text": "已付款"}),
            ("owner_dialogue_analysis", {}),
            ("rd_receipt_context", {"reply_text": "收到了，都没问题", "pending_record_ids": ["rec1"]}),
            ("supplier_dispatch_review", {"fresh_messages_since_approval": []}),
            ("supplier_feedback_analysis", {"owner_text": "改短一点", "candidate_id": "c1", "message_id": "m1"}),
            ("supplier_feedback_preflight", {"owner_text": "改短一点", "candidate_id": "c1", "message_id": "m1"}),
            ("supplier_feedback_review", {"draft_text": "收到，感谢。"}),
            ("supplier_initial_review", {"proposed_draft": "请问本周能否发出？"}),
        ]
        for name, ctx in schema_tasks:
            schema = load_schema(name)
            result = mock.complete_json(task_name=name, system_prompt="test", context=ctx, schema=schema)
            self.assertIsInstance(result, dict)
            # Extra property must fail closed!
            bad = dict(result, unexpected_extra_key="evil")
            with self.assertRaises(SchemaValidationError):
                validate_json_schema(bad, schema)

    def test_fulfillment_rules_guardrails(self) -> None:
        # Agreed feedback window: do not re-chase before deadline
        res = should_chase_within_agreed_window(
            agreed_feedback_deadline=datetime(2026, 11, 10, 18, 0, tzinfo=TZ),
            now=datetime(2026, 11, 10, 10, 0, tzinfo=TZ),
        )
        self.assertFalse(res["chase"])
        res_overdue = should_chase_within_agreed_window(
            agreed_feedback_deadline=datetime(2026, 11, 10, 18, 0, tzinfo=TZ),
            now=datetime(2026, 11, 10, 18, 30, tzinfo=TZ),
        )
        self.assertTrue(res_overdue["chase"])

        # Standard part phrasing: no unprompted split suggestion
        self.assertNotIn("首批", standard_part_delay_question(explicit_split_proposed=False))
        self.assertIn("首批", standard_part_delay_question(explicit_split_proposed=True))

        # Courtesy reply anti-loop
        self.assertTrue(should_prepare_courtesy_reply(supplier_gave_substantive_answer=True, we_already_replied=False, latest_supplier_text="周五发出"))
        self.assertFalse(should_prepare_courtesy_reply(supplier_gave_substantive_answer=False, we_already_replied=True, latest_supplier_text="好的👌"))

        # Daily first @ ignores draft/failed/uncertain sends
        history = [
            {"status": "uncertain", "group": "G1", "contact": "Alex", "sent_at": "2026-11-08T09:00:00+08:00"},
            {"status": "verified_sent", "group": "G1", "contact": "Alex", "sent_at": "2026-11-07T17:00:00+08:00"},
        ]
        self.assertTrue(should_mention_contact_today(history, group="G1", contact="Alex", now="2026-11-08T10:00:00+08:00"))
        history.append({"status": "verified_sent", "group": "G1", "contact": "Alex", "sent_at": "2026-11-08T10:05:00+08:00"})
        self.assertFalse(should_mention_contact_today(history, group="G1", contact="Alex", now="2026-11-08T15:00:00+08:00"))

        # 4-node separation: ship date cannot be subtracted from buyer arrival target
        gap_ship = compute_arrival_target_gap(
            required_arrival="2026-11-10", supplier_plan_date="2026-11-08", plan_node="dispatched", today=date(2026, 11, 8)
        )
        self.assertFalse(gap_ship["calculable"])
        gap_dest = compute_arrival_target_gap(
            required_arrival="2026-11-10", supplier_plan_date="2026-11-12", plan_node="buyer_destination", today=date(2026, 11, 8)
        )
        self.assertTrue(gap_dest["calculable"])
        self.assertEqual(gap_dest["gap_days"], 2)

        # Protected fields violation detection
        violations = detect_protected_field_overwrite(
            before={"quantity": 50, "latest_progress": "old"},
            proposed_patch={"quantity": 40, "latest_progress": "new"},
        )
        self.assertEqual(violations, ["quantity"])


if __name__ == "__main__":
    unittest.main()

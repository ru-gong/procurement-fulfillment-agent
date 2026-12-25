"""Top-level FulfillmentCoordinator wiring all 6 lifecycle stages and pluggable adapters."""
from __future__ import annotations

from typing import Any

from pfa.adapters.im_gateway.base import IMGatewayAdapter, MockIMGatewayAdapter
from pfa.adapters.ledger.base import InMemoryLedgerAdapter, LedgerAdapter
from pfa.adapters.llm.base import LLMProvider, MockLLMProvider
from pfa.bridge.approval_gate import SupplierApprovalGate
from pfa.bridge.inbox import HistoryReconciler, InternalInboxReceiver
from pfa.bridge.outbox import InternalOutbox
from pfa.bridge.routing import MultiOrderRouter
from pfa.connector.read_slot import SharedReadSlot
from pfa.coordinator.dispatch import SupplierDispatchEngine
from pfa.coordinator.escalation import BlockingEscalationEngine
from pfa.coordinator.intake import IntakeManager
from pfa.coordinator.receipt_closeout import ReceiptCloseoutEngine
from pfa.coordinator.reporting import ReportingEngine
from pfa.core.config import FulfillmentConfig
from pfa.core.store import CoordinatorStore


class FulfillmentCoordinator:
    """Unified orchestration facade for multi-order human-in-the-loop procurement fulfillment."""

    def __init__(
        self,
        config: FulfillmentConfig,
        *,
        llm: LLMProvider | None = None,
        ledger: LedgerAdapter | None = None,
        gateway: IMGatewayAdapter | None = None,
    ) -> None:
        self.config = config
        self.store = CoordinatorStore(config.db_path)
        self.llm: LLMProvider = llm or MockLLMProvider()
        self.ledger: LedgerAdapter = ledger or InMemoryLedgerAdapter(
            persist_path=config.runtime_dir / "mock_ledger.json",
            field_map=config.field_map,
        )
        self.gateway: IMGatewayAdapter = gateway or MockIMGatewayAdapter()
        self.read_slot = SharedReadSlot(config.runtime_dir / "read_slot")

        self.inbox = InternalInboxReceiver(runtime_dir=config.runtime_dir / "bridge", identity=config.identity)
        self.history_reconciler = HistoryReconciler(runtime_dir=config.runtime_dir / "bridge", receiver=self.inbox)
        self.router = MultiOrderRouter(store=self.store, identity=config.identity)
        self.internal_outbox = InternalOutbox(store=self.store, identity=config.identity)
        self.approval_gate = SupplierApprovalGate(runtime_dir=config.runtime_dir)

        self.intake = IntakeManager(store=self.store, ledger=self.ledger, identity=config.identity)
        self.dispatch = SupplierDispatchEngine(
            runtime_dir=config.runtime_dir,
            timezone=config.timezone,
            identity=config.identity,
            llm=self.llm,
            gateway=self.gateway,
            approval_gate=self.approval_gate,
            internal_outbox=self.internal_outbox,
        )
        self.receipt_closeout = ReceiptCloseoutEngine(
            runtime_dir=config.runtime_dir,
            timezone=config.timezone,
            schedule=config.schedule,
            store=self.store,
            ledger=self.ledger,
            llm=self.llm,
            internal_outbox=self.internal_outbox,
        )
        self.escalation = BlockingEscalationEngine(
            runtime_dir=config.runtime_dir,
            timezone=config.timezone,
            schedule=config.schedule,
        )
        self.reporting = ReportingEngine(
            runtime_dir=config.runtime_dir,
            timezone=config.timezone,
            schedule=config.schedule,
        )

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> "FulfillmentCoordinator":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def apply_owner_control(self, *, action: str, request_id: str, actor_id: str) -> dict[str, Any]:
        """Apply authenticated owner PAUSE / RESUME / WITHDRAW control commands."""
        if actor_id != self.config.identity.owner_id:
            return {"applied": False, "reason": "unauthorized_control_actor"}
        app = self.store.get_application_by_request_id(request_id)
        if app is None:
            return {"applied": False, "reason": f"request_not_found:{request_id}"}
        rid = app["record_id"]
        if action == "pause":
            updated = self.store.transition_state(rid, "paused", reason="owner_pause_command", actor=actor_id)
            return {"applied": True, "action": "pause", "state": updated["state"]}
        if action == "resume":
            target_state = app.get("resume_state") or "tracking"
            updated = self.store.transition_state(rid, target_state, reason="owner_resume_command", actor=actor_id)
            return {"applied": True, "action": "resume", "state": updated["state"]}
        if action == "withdraw":
            updated = self.store.transition_state(rid, "withdrawn", reason="owner_withdraw_command", actor=actor_id)
            return {"applied": True, "action": "withdraw", "state": updated["state"]}
        return {"applied": False, "reason": f"unknown_control_action:{action}"}

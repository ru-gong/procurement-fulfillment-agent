"""Stage 5: Post-shipment R&D receipt confirmation, contextual multi-batch reply, and closeout."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pfa.adapters.ledger.base import LedgerAdapter
from pfa.adapters.llm.base import LLMProvider, load_schema
from pfa.bridge.outbox import InternalOutbox
from pfa.core.calendar_utils import aware, is_business_time, stamp
from pfa.core.config import ScheduleConfig
from pfa.core.security import atomic_json_write, ensure_private_dir, read_json
from pfa.core.store import CoordinationError, CoordinatorStore


SHIPPING_STATES = frozenset({"all_carrier_signed", "all_dispatched"})


class ReceiptCloseoutError(RuntimeError):
    """Raised when R&D contact authorization or receipt closeout preconditions fail."""


class ReceiptCloseoutEngine:
    """Stop supplier chasing after full shipment/sign-off and confirm physical receipt with R&D."""

    def __init__(
        self,
        *,
        runtime_dir: str | Path,
        timezone: str,
        schedule: ScheduleConfig,
        store: CoordinatorStore,
        ledger: LedgerAdapter,
        llm: LLMProvider,
        internal_outbox: InternalOutbox,
    ) -> None:
        self.root = ensure_private_dir(Path(runtime_dir) / "receipt_closeout")
        self.state_path = self.root / "state.json"
        self.timezone = timezone
        self.schedule = schedule
        self.store = store
        self.ledger = ledger
        self.llm = llm
        self.internal_outbox = internal_outbox
        self._schema = load_schema("rd_receipt_context")

    def _load(self) -> dict[str, Any]:
        return read_json(self.state_path, {"schema_version": 1, "batches": {}})

    def _save(self, data: dict[str, Any]) -> None:
        atomic_json_write(self.state_path, data)

    def compute_inquiry_due_at(self, *, shipping_state: str, event_at: datetime | str) -> datetime:
        """Carrier signed -> due immediately; supplier full dispatch only -> due after +2 calendar days."""
        if shipping_state not in SHIPPING_STATES:
            raise ReceiptCloseoutError(f"unsupported_shipping_state:{shipping_state}")
        ts = aware(event_at, self.timezone)
        return ts if shipping_state == "all_carrier_signed" else ts + timedelta(days=2)

    def mark_supplier_phase_complete(
        self,
        *,
        record_id: str,
        main_record_id: str,
        shipping_state: str,
        shipped_quantity: int,
        expected_quantity: int,
        event_at: datetime | str,
        source_ref: str,
        authorized_rd_open_ids: list[str],
    ) -> dict[str, Any]:
        """Transition batch from supplier chasing into R&D receipt closeout if full quantity is verified."""
        if shipping_state not in SHIPPING_STATES:
            raise ReceiptCloseoutError(f"unsupported_shipping_state:{shipping_state}")
        if shipped_quantity != expected_quantity or shipped_quantity <= 0:
            raise ReceiptCloseoutError("partial_or_unknown_quantity_cannot_close_supplier_phase")
        if not authorized_rd_open_ids:
            raise ReceiptCloseoutError("authorized_rd_requester_required")

        due_dt = self.compute_inquiry_due_at(shipping_state=shipping_state, event_at=event_at)
        self.store.transition_state(
            record_id,
            "receipt_closeout",
            reason=f"supplier_phase_complete:{shipping_state}",
            actor="coordinator",
        )
        data = self._load()
        entry = {
            "record_id": record_id,
            "main_record_id": main_record_id,
            "shipping_state": shipping_state,
            "quantity": shipped_quantity,
            "event_at": stamp(event_at, self.timezone),
            "inquiry_due_at": stamp(due_dt, self.timezone),
            "source_ref": source_ref,
            "authorized_rd_open_ids": list(authorized_rd_open_ids),
            "asked": False,
            "asked_message_id": None,
            "status": "awaiting_inquiry",
            "exceptions": [],
            "updated_at": stamp(),
        }
        data["batches"][record_id] = entry
        self._save(data)
        return entry

    def send_due_rd_inquiry(
        self,
        *,
        record_id: str,
        rd_open_id: str,
        part_label: str,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Send one scoped internal receipt inquiry to an authorized R&D requester during business hours."""
        current = aware(now, self.timezone)
        data = self._load()
        entry = data["batches"].get(record_id)
        if entry is None:
            raise ReceiptCloseoutError(f"receipt_batch_not_found:{record_id}")
        if rd_open_id not in entry["authorized_rd_open_ids"]:
            raise ReceiptCloseoutError("rd_contact_not_authorized_for_this_batch")
        if entry["asked"]:
            return {"sent": False, "reason": "already_asked", "entry": entry}
        if current < aware(entry["inquiry_due_at"], self.timezone):
            return {"sent": False, "reason": "not_due_yet", "due_at": entry["inquiry_due_at"]}
        if not is_business_time(
            current,
            tz=self.timezone,
            start=self.schedule.business_hours_start,
            end=self.schedule.business_hours_end,
            holiday_dates=self.schedule.holiday_dates,
            extra_workdays=self.schedule.extra_workdays,
        ):
            return {"sent": False, "reason": "outside_business_hours"}

        body = f"你好，麻烦确认一下这批 {part_label}（{entry['quantity']}件）是否已经收到，以及物料有没有问题？"
        res = self.internal_outbox.send_and_verify(
            dedup_key=f"rd_receipt:{record_id}:{rd_open_id}",
            purpose="rd_receipt_inquiry",
            recipient_id=rd_open_id,
            body=body,
            record_id=record_id,
        )
        if res.get("status") != "sent":
            return {"sent": False, "reason": res.get("status"), "outbox": res}

        entry["asked"] = True
        entry["asked_rd_open_id"] = rd_open_id
        entry["asked_message_id"] = res["message_id"]
        entry["status"] = "awaiting_rd_reply"
        entry["updated_at"] = stamp(current, self.timezone)
        self._save(data)
        return {"sent": True, "message_id": res["message_id"], "entry": entry}

    def process_rd_reply(
        self,
        *,
        rd_open_id: str,
        message_id: str,
        reply_text: str,
    ) -> dict[str, Any]:
        """Resolve contextual single- or multi-batch R&D replies; log exceptions or close delivery tracking."""
        data = self._load()
        pending_batches = [
            b
            for b in data["batches"].values()
            if b.get("status") == "awaiting_rd_reply" and b.get("asked_rd_open_id") == rd_open_id
        ]
        if not pending_batches:
            return {"handled": False, "reason": "no_pending_rd_inquiry_for_sender"}

        pending_ids = [b["record_id"] for b in pending_batches]
        analysis = self.llm.complete_json(
            task_name="rd_receipt_context",
            system_prompt=(
                "Interpret R&D receipt reply across pending asked batches. "
                "'Got message'/'OK' is NOT physical receipt. Only mark received_all=true when clear."
            ),
            context={
                "rd_open_id": rd_open_id,
                "message_id": message_id,
                "reply_text": reply_text,
                "pending_record_ids": pending_ids,
            },
            schema=self._schema,
        )

        closed: list[str] = []
        exceptions_logged: list[str] = []
        for decision in analysis["decisions"]:
            rid = decision["record_id"]
            entry = data["batches"].get(rid)
            if not entry or rid not in pending_ids:
                continue
            if decision["certainty"] != "clear":
                continue
            if decision["issue"] == "reported":
                entry["status"] = "receipt_exception_open"
                entry["exceptions"].append(
                    {
                        "source_message_id": decision["source_message_id"],
                        "quote": decision["quote"],
                        "reason": decision["reason"],
                        "recorded_at": stamp(),
                    }
                )
                self.ledger.verified_update(
                    "main",
                    entry["main_record_id"],
                    {
                        self.ledger.map_field("main", "stage"): "receipt_exception",
                        self.ledger.map_field("main", "pending_items"): f"R&D exception: {decision['quote']}",
                    },
                )
                exceptions_logged.append(rid)
            elif decision["received_all"] is True and decision["issue"] == "none":
                # Closes delivery tracking ONLY; does NOT assert warehousing, QC acceptance, or payment.
                entry["status"] = "delivery_closed"
                entry["confirmed_receipt_message_id"] = decision["source_message_id"]
                entry["updated_at"] = stamp()
                self.store.transition_state(
                    rid,
                    "completed",
                    reason="rd_confirmed_physical_receipt_no_issue",
                    actor=rd_open_id,
                )
                self.ledger.verified_update(
                    "main",
                    entry["main_record_id"],
                    {
                        self.ledger.map_field("main", "stage"): "delivery_closed_rd_received",
                        self.ledger.map_field("main", "received_quantity"): entry["quantity"],
                    },
                )
                closed.append(rid)

        self._save(data)
        return {
            "handled": True,
            "closed_record_ids": closed,
            "exception_record_ids": exceptions_logged,
            "needs_clarification": analysis["needs_clarification"],
            "reason": analysis["reason"],
        }

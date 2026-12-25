"""Audited internal P2P outbox with send + readback verification.

Intentionally contains ZERO supplier-group sending functionality.
"""
from __future__ import annotations

from typing import Any, Callable
import uuid

from pfa.core.calendar_utils import stamp
from pfa.core.security import IdentityPolicy
from pfa.core.store import CoordinatorStore


class InternalOutbox:
    """Deliver internal P2P messages (owner notifications, buyer handoff, R&D checks) with readback."""

    def __init__(
        self,
        *,
        store: CoordinatorStore,
        identity: IdentityPolicy,
        transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.store = store
        self.identity = identity
        self.identity.validate_startup()
        self._transport = transport or self._mock_transport
        self.delivered_log: list[dict[str, Any]] = []

    def _mock_transport(self, item: dict[str, Any]) -> dict[str, Any]:
        mid = f"om_int_{uuid.uuid4().hex[:10]}"
        chat_id = item.get("chat_id") or f"oc_p2p_{item['recipient_id']}"
        receipt = {
            "schema_version": 1,
            "status": "verified_sent",
            "app_id": self.identity.app_id,
            "profile": self.identity.profile,
            "bot_open_id": self.identity.bot_open_id,
            "target_sender_id": item["recipient_id"],
            "send": {"message_id": mid, "chat_id": chat_id},
            "readback": {"message_id": mid, "chat_id": chat_id, "verified": True, "body": item["body"]},
            "verified_at": stamp(),
        }
        self.delivered_log.append(dict(receipt))
        return receipt

    def send_and_verify(
        self,
        *,
        dedup_key: str,
        purpose: str,
        recipient_id: str,
        body: str,
        record_id: str | None = None,
        chat_id: str | None = None,
        payload: dict[str, Any] | None = None,
        application_version: int | None = None,
    ) -> dict[str, Any]:
        """Enqueue, mark submitting before crossing transport boundary, send, and verify readback."""
        created, row = self.store.enqueue_outbox(
            dedup_key=dedup_key,
            purpose=purpose,
            recipient_id=recipient_id,
            body=body,
            payload=payload or {},
            record_id=record_id,
            chat_id=chat_id,
            application_version=application_version,
        )
        if not created and row["status"] in {"sent", "uncertain"}:
            return {"outbox_id": row["id"], "status": row["status"], "deduplicated": True, "receipt": row.get("receipt")}

        outbox_id = row["id"]
        self.store.mark_outbox_submitting(outbox_id)
        try:
            receipt = self._transport(row)
        except Exception as exc:
            self.store.mark_outbox_uncertain(outbox_id, error=str(exc))
            return {"outbox_id": outbox_id, "status": "uncertain", "error": str(exc)}

        send_info = receipt.get("send") or {}
        readback = receipt.get("readback") or {}
        if (
            receipt.get("status") != "verified_sent"
            or receipt.get("app_id") != self.identity.app_id
            or readback.get("verified") is not True
            or send_info.get("message_id") != readback.get("message_id")
            or send_info.get("chat_id") != readback.get("chat_id")
        ):
            self.store.mark_outbox_uncertain(outbox_id, error="internal_readback_mismatch")
            return {"outbox_id": outbox_id, "status": "uncertain", "error": "internal_readback_mismatch"}

        msg_id = str(send_info["message_id"])
        real_chat = str(send_info["chat_id"])
        self.store.mark_outbox_sent(outbox_id, message_id=msg_id, receipt=receipt)
        if record_id:
            self.store.register_route(
                message_id=msg_id,
                record_id=record_id,
                chat_id=real_chat,
                sender_id=recipient_id,
                purpose=purpose,
            )
        return {"outbox_id": outbox_id, "status": "sent", "message_id": msg_id, "chat_id": real_chat, "receipt": receipt}

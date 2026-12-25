"""Fail-closed internal bot P2P inbox receiver and bounded history reconciler.

Holds NO supplier-group send capability. Incoming messages are immutable evidence,
never executable commands.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from pfa.core.calendar_utils import aware, stamp
from pfa.core.security import IdentityPolicy, atomic_json_write, content_hash, ensure_private_dir, read_json


class InternalInboxReceiver:
    """Persist verified internal P2P events into immutable sha256(message_id).json files."""

    def __init__(self, *, runtime_dir: str | Path, identity: IdentityPolicy) -> None:
        self.runtime_dir = ensure_private_dir(runtime_dir)
        self.inbox_dir = ensure_private_dir(self.runtime_dir / "inbox")
        self.identity = identity
        self.identity.validate_startup()

    def _event_file(self, message_id: str) -> Path:
        return self.inbox_dir / f"{content_hash(message_id)}.json"

    def accept_event(
        self,
        event: dict[str, Any],
        *,
        allowed_senders: set[str],
        allowed_chats: set[str] | None = None,
    ) -> dict[str, Any]:
        """Validate sender/chat/type and persist immutably by message_id."""
        msg_id = str(event.get("message_id") or "").strip()
        sender_id = str(event.get("sender_id") or "").strip()
        sender_type = str(event.get("sender_type") or "user").strip()
        chat_id = str(event.get("chat_id") or "").strip()
        chat_type = str(event.get("chat_type") or "").strip()

        if not msg_id or not sender_id or not chat_id:
            return {"accepted": False, "reason": "missing_identity_fields"}
        if chat_type != "p2p":
            return {"accepted": False, "reason": "non_p2p_chat_rejected"}
        if sender_type == "bot" or sender_id == self.identity.bot_open_id:
            return {"accepted": False, "reason": "bot_self_message_ignored"}
        if sender_id not in allowed_senders:
            return {"accepted": False, "reason": "unverified_sender_rejected"}
        if allowed_chats is not None and chat_id not in allowed_chats:
            return {"accepted": False, "reason": "unverified_chat_rejected"}

        target = self._event_file(msg_id)
        if target.exists():
            existing = read_json(target)
            if existing.get("event", {}).get("content") != event.get("content"):
                return {"accepted": False, "reason": "duplicate_message_id_content_mismatch", "path": str(target)}
            return {"accepted": True, "duplicate": True, "message_id": msg_id, "path": str(target)}

        envelope = {
            "schema_version": 1,
            "app_id": self.identity.app_id,
            "profile": self.identity.profile,
            "bot_open_id": self.identity.bot_open_id,
            "received_at": stamp(),
            "event": dict(event),
        }
        atomic_json_write(target, envelope)
        return {"accepted": True, "duplicate": False, "message_id": msg_id, "path": str(target)}


class HistoryReconciler:
    """Bounded paginated catch-up with late-message watermark protection against regression."""

    def __init__(self, *, runtime_dir: str | Path, receiver: InternalInboxReceiver) -> None:
        self.runtime_dir = ensure_private_dir(runtime_dir)
        self.receiver = receiver
        self.status_path = self.runtime_dir / "history_status.json"

    def reconcile(
        self,
        *,
        fetch_page: Callable[[str | None], dict[str, Any]],
        allowed_senders: set[str],
        allowed_chats: set[str] | None = None,
        max_pages: int = 5,
    ) -> dict[str, Any]:
        status = read_json(
            self.status_path,
            {"caught_up": False, "watermark_at": None, "late_messages_pending_merge": []},
        )
        page_token: str | None = None
        accepted_new = 0
        late_count = 0
        watermark = aware(status["watermark_at"]) if status.get("watermark_at") else None
        caught_up = False

        for _ in range(max_pages):
            page = fetch_page(page_token)
            items = list(page.get("items") or [])
            for item in items:
                res = self.receiver.accept_event(item, allowed_senders=allowed_senders, allowed_chats=allowed_chats)
                if not res.get("accepted") or res.get("duplicate"):
                    continue
                accepted_new += 1
                created_raw = item.get("create_time")
                if created_raw:
                    created_dt = aware(created_raw)
                    if watermark is not None and created_dt <= watermark:
                        # Late historical message arrives after a newer real-time message:
                        # record for source attribution only; never regress current summary/state.
                        status["late_messages_pending_merge"].append(
                            {
                                "message_id": item["message_id"],
                                "create_time": created_raw,
                                "reason": "late_historical_do_not_regress_current_state",
                            }
                        )
                        late_count += 1
                    else:
                        watermark = created_dt
            if not page.get("has_more"):
                caught_up = True
                break
            page_token = page.get("page_token")
            if not page_token:
                break

        status["caught_up"] = caught_up
        status["watermark_at"] = stamp(watermark) if watermark else status.get("watermark_at")
        status["last_reconciled_at"] = stamp()
        atomic_json_write(self.status_path, status)
        return {
            "caught_up": caught_up,
            "accepted_new": accepted_new,
            "late_messages": late_count,
            "watermark_at": status["watermark_at"],
        }

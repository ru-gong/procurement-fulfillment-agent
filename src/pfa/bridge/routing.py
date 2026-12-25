"""Multi-application message routing, ambiguity clarification, and owner-only control commands."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from pfa.core.calendar_utils import stamp
from pfa.core.security import IdentityPolicy
from pfa.core.store import CoordinatorStore


CONTROL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pause", re.compile(r"^(?:PAUSE|暂停跟单)\s+([A-Za-z0-9_-]+)$", re.IGNORECASE)),
    ("resume", re.compile(r"^(?:RESUME|恢复跟单)\s+([A-Za-z0-9_-]+)$", re.IGNORECASE)),
    ("withdraw", re.compile(r"^(?:WITHDRAW|撤回申请)\s+([A-Za-z0-9_-]+)$", re.IGNORECASE)),
)


@dataclass(frozen=True)
class RoutingResult:
    outcome: str  # "routed" | "ambiguous" | "control_command" | "ignored"
    record_id: str | None = None
    request_id: str | None = None
    candidates: tuple[str, ...] = ()
    clarification_prompt: str | None = None
    control_command: dict[str, str] | None = None
    reason: str = ""


class MultiOrderRouter:
    """Route internal P2P messages across concurrent applications without guessing."""

    def __init__(self, *, store: CoordinatorStore, identity: IdentityPolicy) -> None:
        self.store = store
        self.identity = identity

    def parse_owner_control(self, event: dict[str, Any]) -> dict[str, str] | None:
        """Accept PAUSE/RESUME/WITHDRAW only from authenticated owner P2P messages."""
        if not self.identity.is_owner_p2p(
            sender_id=event.get("sender_id"),
            chat_id=event.get("chat_id"),
            chat_type=event.get("chat_type", "p2p"),
        ):
            return None
        text = str(event.get("content") or "").strip()
        for action, pattern in CONTROL_PATTERNS:
            match = pattern.fullmatch(text)
            if match:
                return {"action": action, "request_id": match.group(1), "message_id": str(event.get("message_id", ""))}
        return None

    def route_message(self, event: dict[str, Any]) -> RoutingResult:
        """Deterministically route an inbound internal message or hold it for clarification."""
        control = self.parse_owner_control(event)
        if control is not None:
            return RoutingResult(outcome="control_command", control_command=control, request_id=control["request_id"])

        msg_id = str(event.get("message_id") or "")
        sender_id = str(event.get("sender_id") or "")
        text = str(event.get("content") or "").strip()
        reply_to = event.get("reply_to")

        # 1. Exact native reply-chain match first.
        reply_hit = self.store.lookup_route(reply_to) if reply_to else None

        # 2. Explicit request_id mention in message text.
        active_apps = self.store.list_applications(
            states=("intake_review", "internal_handoff", "awaiting_summary_confirm", "activating", "tracking", "paused")
        )
        sender_apps = [a for a in active_apps if a.get("buyer_id") == sender_id or sender_id == self.identity.owner_id]
        explicit_hits = [a for a in sender_apps if a.get("request_id") and a["request_id"] in text]

        if reply_hit and explicit_hits:
            if len(explicit_hits) == 1 and explicit_hits[0]["record_id"] == reply_hit["record_id"]:
                return self._record_routed(msg_id, event, explicit_hits[0], "reply_and_request_id_match")
            # Conflict between reply parent and mentioned request_id -> hold for clarification!
            cands = tuple(sorted({reply_hit["record_id"], *(a["record_id"] for a in explicit_hits)}))
            return self._record_ambiguous(msg_id, event, cands, sender_apps, "reply_vs_request_id_conflict")

        if reply_hit:
            app = self.store.get_application(reply_hit["record_id"])
            if app:
                return self._record_routed(msg_id, event, app, "reply_chain_match")

        if len(explicit_hits) == 1:
            return self._record_routed(msg_id, event, explicit_hits[0], "explicit_request_id_match")

        # 3. Unique registered group name match.
        group_hits = [
            a
            for a in sender_apps
            if a.get("fields", {}).get("group_name") and a["fields"]["group_name"] in text
        ]
        if len(group_hits) == 1:
            return self._record_routed(msg_id, event, group_hits[0], "unique_group_name_match")

        # 4. Single active application for this sender -> unambiguous.
        if len(sender_apps) == 1:
            return self._record_routed(msg_id, event, sender_apps[0], "single_active_application")

        # 5. Multiple active applications without explicit reference -> NEVER guess by recency.
        if len(sender_apps) > 1:
            cands = tuple(a["record_id"] for a in sender_apps)
            return self._record_ambiguous(msg_id, event, cands, sender_apps, "multiple_active_applications")

        self.store.record_inbox(message_id=msg_id, payload=event, status="ignored", reason="no_matching_application")
        return RoutingResult(outcome="ignored", reason="no_matching_application")

    def _record_routed(self, msg_id: str, event: dict[str, Any], app: dict[str, Any], reason: str) -> RoutingResult:
        self.store.record_inbox(
            message_id=msg_id,
            payload=event,
            status="routed",
            record_id=app["record_id"],
            reason=reason,
        )
        return RoutingResult(
            outcome="routed",
            record_id=app["record_id"],
            request_id=app["request_id"],
            reason=reason,
        )

    def _record_ambiguous(
        self,
        msg_id: str,
        event: dict[str, Any],
        candidates: tuple[str, ...],
        apps: list[dict[str, Any]],
        reason: str,
    ) -> RoutingResult:
        by_id = {a["record_id"]: a for a in apps}
        lines = ["当前有多笔在途交接/跟单，请回复序号或申请编号确认这条消息对应哪一笔："]
        for idx, rid in enumerate(candidates, start=1):
            app = by_id.get(rid) or self.store.get_application(rid) or {}
            gname = (app.get("fields") or {}).get("group_name", "未知群")
            req_id = app.get("request_id", rid)
            lines.append(f"{idx}. {req_id}（{gname}）")
        prompt = "\n".join(lines)
        self.store.record_inbox(
            message_id=msg_id,
            payload=event,
            status="ambiguous",
            candidates=candidates,
            reason=reason,
        )
        return RoutingResult(
            outcome="ambiguous",
            candidates=candidates,
            clarification_prompt=prompt,
            reason=reason,
        )

    def resolve_clarification(
        self,
        *,
        candidate_record_ids: tuple[str, ...],
        clarification_text: str,
    ) -> str | None:
        """Resolve numbered reply (1..N) or exact request_id without converting selection digits into quantities."""
        cleaned = clarification_text.strip()
        if cleaned.isdigit():
            idx = int(cleaned)
            if 1 <= idx <= len(candidate_record_ids):
                return candidate_record_ids[idx - 1]
        for rid in candidate_record_ids:
            app = self.store.get_application(rid)
            if app and (app["request_id"] == cleaned or app["request_id"] in cleaned):
                return rid
        return None

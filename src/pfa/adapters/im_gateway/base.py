"""Decoupled external supplier IM gateway contract, local simulator, and HTTP client.

No reverse engineering or local messaging client database access is used.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from copy import deepcopy
import json
from typing import Any
import urllib.error
import urllib.request
import uuid

from pfa.core.calendar_utils import stamp
from pfa.core.security import load_secret_file


class GatewayError(RuntimeError):
    """Definitive external gateway failure (request rejected or never submitted)."""


class GatewayUncertainError(RuntimeError):
    """Raised when an external send crossed the network boundary with an unknown outcome.

    Callers MUST NOT auto-retry; readback verification is required instead.
    """


class IMGatewayAdapter(ABC):
    """Abstract interface for external supplier group read/send gateways."""

    @abstractmethod
    def submit_read(self, *, group: str, limit: int = 20) -> str:
        raise NotImplementedError

    @abstractmethod
    def poll_job(self, job_id: str) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def send_message(
        self,
        *,
        group: str,
        text: str,
        mention_contact: str | None = None,
        approval_fingerprint: str,
    ) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def verify_readback(self, *, group: str, expected_text: str) -> dict[str, Any]:
        raise NotImplementedError


class MockIMGatewayAdapter(IMGatewayAdapter):
    """In-memory multi-group supplier IM simulator supporting OCR jitter & timeout faults."""

    def __init__(self) -> None:
        self.groups: dict[str, list[dict[str, Any]]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.sent_log: list[dict[str, Any]] = []
        self.next_send_fault: str | None = None  # None | "uncertain_timeout" | "rejected"
        self.read_ocr_jitter: bool = False

    def seed_group(self, group: str, messages: list[dict[str, Any]]) -> None:
        self.groups[group] = deepcopy(messages)

    def push_supplier_message(self, group: str, sender: str, text: str, *, msg_id: str | None = None) -> dict[str, Any]:
        msg = {
            "id": msg_id or f"ext_{uuid.uuid4().hex[:8]}",
            "type": "text",
            "sender": sender,
            "text": text,
            "quote": "",
            "shared_history": False,
            "sender_unknown": False,
            "unrecognized": False,
            "uncertain": False,
            "uncertain_parts": [],
        }
        self.groups.setdefault(group, []).append(msg)
        return deepcopy(msg)

    def submit_read(self, *, group: str, limit: int = 20) -> str:
        if group not in self.groups:
            raise GatewayError(f"group_not_found:{group}")
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        window = deepcopy(self.groups[group][-limit:])
        if self.read_ocr_jitter:
            # Inject benign CJK/ASCII boundary whitespace jitter (never inside alphanumeric tokens).
            for item in window:
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    item["text"] = (
                        item["text"]
                        .replace("CNC加工", "CNC 加工")
                        .replace("11月", "11 月")
                        .replace("10日", "10 日")
                    )
        self.jobs[job_id] = {
            "id": job_id,
            "type": "read_messages",
            "status": "completed",
            "params": {"conversation": group, "limit": limit, "transcribe_voice": True},
            "result": {
                "conversation": group,
                "is_group": True,
                "count": len(window),
                "messages": window,
            },
            "finished_at": stamp(),
        }
        return job_id

    def poll_job(self, job_id: str) -> dict[str, Any]:
        if job_id not in self.jobs:
            raise GatewayError(f"job_not_found:{job_id}")
        return deepcopy(self.jobs[job_id])

    def send_message(
        self,
        *,
        group: str,
        text: str,
        mention_contact: str | None = None,
        approval_fingerprint: str,
    ) -> dict[str, Any]:
        if not approval_fingerprint:
            raise GatewayError("approval_fingerprint_required")
        if group not in self.groups:
            raise GatewayError(f"group_not_found:{group}")
        fault = self.next_send_fault
        self.next_send_fault = None
        if fault == "rejected":
            raise GatewayError("remote_rejected_before_delivery")
        if fault == "uncertain_timeout":
            # Simulate packet delivered to remote host before HTTP response timed out.
            self.push_supplier_message(group, "me", text)
            raise GatewayUncertainError("http_read_timeout_after_submit")

        msg = self.push_supplier_message(group, "me", text)
        receipt = {
            "status": "submitted",
            "group": group,
            "message_id": msg["id"],
            "text": text,
            "mention_contact": mention_contact,
            "approval_fingerprint": approval_fingerprint,
            "sent_at": stamp(),
        }
        self.sent_log.append(deepcopy(receipt))
        return receipt

    def verify_readback(self, *, group: str, expected_text: str) -> dict[str, Any]:
        msgs = self.groups.get(group) or []
        for msg in reversed(msgs[-10:]):
            if msg.get("sender") == "me" and msg.get("text") == expected_text:
                return {"verified": True, "matched_message_id": msg["id"], "readback_at": stamp()}
        return {"verified": False, "matched_message_id": None, "readback_at": stamp()}


class RemoteHTTPGatewayAdapter(IMGatewayAdapter):
    """Reference HTTP client for a decoupled external IM gateway (WS push + async HTTP jobs)."""

    def __init__(self, *, http_base: str, api_key_file: str, timeout_seconds: int = 30) -> None:
        self.http_base = http_base.rstrip("/")
        self.api_key_file = api_key_file
        self.timeout_seconds = timeout_seconds

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "X-API-Key": load_secret_file(self.api_key_file),
        }

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"{self.http_base}{path}", data=data, headers=self._headers(), method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except TimeoutError as exc:
            raise GatewayUncertainError(f"gateway_timeout:{path}") from exc
        except urllib.error.URLError as exc:
            if method == "POST" and "/send" in path:
                raise GatewayUncertainError(f"gateway_uncertain_send:{exc}") from exc
            raise GatewayError(f"gateway_http_error:{exc}") from exc

    def submit_read(self, *, group: str, limit: int = 20) -> str:
        resp = self._request(
            "POST",
            "/jobs",
            {"type": "read_messages", "conversation": group, "limit": limit, "transcribe_voice": True},
        )
        return str(resp["job_id"])

    def poll_job(self, job_id: str) -> dict[str, Any]:
        return self._request("GET", f"/jobs/{job_id}")

    def send_message(
        self,
        *,
        group: str,
        text: str,
        mention_contact: str | None = None,
        approval_fingerprint: str,
    ) -> dict[str, Any]:
        if not approval_fingerprint:
            raise GatewayError("approval_fingerprint_required")
        payload: dict[str, Any] = {
            "type": "send_message",
            "conversation": group,
            "text": text,
            "idempotency_key": approval_fingerprint,
        }
        if mention_contact:
            payload["mention"] = mention_contact
        return self._request("POST", "/send", payload)

    def verify_readback(self, *, group: str, expected_text: str) -> dict[str, Any]:
        job_id = self.submit_read(group=group, limit=10)
        job = self.poll_job(job_id)
        if job.get("status") != "completed":
            return {"verified": False, "job_status": job.get("status")}
        messages = job.get("result", {}).get("messages") or []
        for msg in reversed(messages):
            if msg.get("sender") == "me" and msg.get("text") == expected_text:
                return {"verified": True, "matched_message_id": msg.get("id"), "readback_at": stamp()}
        return {"verified": False, "matched_message_id": None, "readback_at": stamp()}

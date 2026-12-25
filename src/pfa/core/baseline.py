"""Chained write-baseline verifier that protects human edits in online ledgers.

Before updating managed fields in an online table, the worker verifies that the
current online values match its last verified write (or an audited chain of
verified coordinator writes). Any unattributed manual edit raises a conflict
and is preserved rather than overwritten.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from pfa.core.calendar_utils import stamp
from pfa.core.security import atomic_json_write, content_hash, read_json


class BaselineConflictError(RuntimeError):
    """Raised when an online record was manually modified outside the verified chain."""


class BaselineChain:
    """Append-only hash-linked chain of verified ledger updates for one record."""

    def __init__(self, path: str | Path, *, record_id: str, app_id: str) -> None:
        self.path = Path(path)
        self.record_id = record_id
        self.app_id = app_id

    def _load(self) -> dict[str, Any]:
        data = read_json(self.path)
        if data is None:
            return {"schema_version": 1, "record_id": self.record_id, "app_id": self.app_id, "entries": []}
        if data.get("record_id") != self.record_id or data.get("app_id") != self.app_id:
            raise BaselineConflictError("baseline_identity_mismatch")
        return data

    def append_verified_write(
        self,
        *,
        before_fields: dict[str, Any],
        after_fields: dict[str, Any],
        updated_fields: list[str],
        verified_readback: bool,
    ) -> dict[str, Any]:
        if verified_readback is not True:
            raise BaselineConflictError("readback_verification_required")
        data = self._load()
        entries = data["entries"]
        prev_hash = entries[-1]["entry_hash"] if entries else "GENESIS"
        entry = {
            "seq": len(entries) + 1,
            "prev_hash": prev_hash,
            "before_hash": content_hash(before_fields),
            "after_hash": content_hash(after_fields),
            "before_fields": before_fields,
            "after_fields": after_fields,
            "updated_fields": sorted(updated_fields),
            "recorded_at": stamp(),
        }
        entry["entry_hash"] = content_hash(entry)
        entries.append(entry)
        atomic_json_write(self.path, data)
        return entry

    def verify_can_write(
        self,
        *,
        worker_last_written: dict[str, Any] | None,
        current_online_fields: dict[str, Any],
        managed_keys: list[str],
    ) -> None:
        """Verify that current online managed fields match the last known safe baseline."""
        online_slice = {k: current_online_fields.get(k) for k in managed_keys}
        if worker_last_written is None:
            return
        worker_slice = {k: worker_last_written.get(k) for k in managed_keys}
        if online_slice == worker_slice:
            return

        # Walk verified coordinator baseline chain starting from worker_slice.
        data = self._load()
        state = dict(worker_slice)
        advanced = False
        prev_hash = "GENESIS"
        for entry in data["entries"]:
            if entry.get("prev_hash") != prev_hash:
                raise BaselineConflictError("baseline_chain_broken")
            prev_hash = entry["entry_hash"]
            before_slice = {k: entry["before_fields"].get(k) for k in managed_keys}
            if before_slice == state:
                state = {k: entry["after_fields"].get(k) for k in managed_keys}
                advanced = True
        if advanced and state == online_slice:
            return
        raise BaselineConflictError("manual_edit_detected_preserve_human_values")

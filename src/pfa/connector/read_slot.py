"""Durable cross-group FIFO shared read slot for serializing external gateway reads.

An in-flight or uncertain read submission retains its slot reservation even if
the local process exits. Only durable terminal proof releases capacity.
"""
from __future__ import annotations

import fcntl
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable

from pfa.core.security import atomic_json_write, ensure_private_dir, read_json


WAITER_TTL_SECONDS = 180


def _valid_group_name(group: str) -> bool:
    return isinstance(group, str) and bool(group.strip()) and len(group) <= 200 and not any(c in group for c in "\r\n\x00")


class SharedReadSlot:
    """File-locked FIFO reservation coordinator across multiple monitored groups."""

    def __init__(self, slot_dir: str | Path, *, source_id: str = "external_im_gateway") -> None:
        self.root = ensure_private_dir(slot_dir)
        self.source_id = source_id
        self.lock_file = self.root / "slot.lock"
        self.state_file = self.root / "slot.json"

    def _is_releasable(self, runtime_dir: Path) -> bool:
        reader_state = read_json(runtime_dir / "reader_state.json", {})
        if not isinstance(reader_state, dict):
            return False
        phase = reader_state.get("phase")
        if phase in {"ready", "complete"}:
            return True
        # Proven terminal failure also releases capacity without clearing its own blocked state.
        if phase == "blocked" and reader_state.get("terminal_receipt_verified") is True:
            return True
        return False

    def _prune_waiters(self, state: dict[str, Any], now_epoch: float) -> list[dict[str, Any]]:
        queue = state.get("waiters") or []
        result: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for item in queue:
            if not isinstance(item, dict):
                continue
            rdir = item.get("runtime_dir")
            grp = item.get("group")
            seen_at = item.get("last_seen_at")
            if not isinstance(rdir, str) or not _valid_group_name(str(grp)):
                continue
            if not isinstance(seen_at, (int, float)) or not math.isfinite(seen_at):
                continue
            if now_epoch - seen_at > WAITER_TTL_SECONDS:
                continue
            key = (rdir, str(grp))
            if key in seen:
                continue
            seen.add(key)
            result.append(dict(item))
        return result

    def run_with_slot(
        self,
        *,
        caller_runtime: str | Path,
        group: str,
        callback: Callable[[], dict[str, Any]],
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Acquire FIFO slot or return waiting status; run callback while slot is reserved."""
        if not _valid_group_name(group):
            raise ValueError("invalid_group_name")
        runtime = ensure_private_dir(caller_runtime).resolve()
        runtime_str = str(runtime)
        stamp_epoch = time.time() if now_epoch is None else float(now_epoch)

        with open(self.lock_file, "a", encoding="utf-8") as lock_handle:
            os.chmod(self.lock_file, 0o600)
            try:
                fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"ok": True, "pending": True, "phase": "waiting_global_read_slot", "next_poll_seconds": 10}

            state = read_json(self.state_file, {}) or {}
            waiters = self._prune_waiters(state, stamp_epoch)
            owner = state.get("runtime_dir")

            if owner:
                owner_path = Path(owner)
                if owner_path.exists() and self._is_releasable(owner_path):
                    owner = None
                    state["runtime_dir"] = None
                    state["released_at"] = stamp_epoch

            if owner != runtime_str:
                existing = next((w for w in waiters if w["runtime_dir"] == runtime_str), None)
                if existing is not None:
                    existing["last_seen_at"] = stamp_epoch
                else:
                    waiters.append(
                        {
                            "runtime_dir": runtime_str,
                            "group": group,
                            "enqueued_at": stamp_epoch,
                            "last_seen_at": stamp_epoch,
                        }
                    )
                if owner is not None or waiters[0]["runtime_dir"] != runtime_str:
                    state["waiters"] = waiters
                    atomic_json_write(self.state_file, state)
                    pos = next(i + 1 for i, w in enumerate(waiters) if w["runtime_dir"] == runtime_str)
                    return {
                        "ok": True,
                        "pending": True,
                        "phase": "waiting_global_read_slot",
                        "queue_position": pos,
                        "next_poll_seconds": 10,
                    }
                waiters = waiters[1:]

            atomic_json_write(
                self.state_file,
                {
                    "source": self.source_id,
                    "runtime_dir": runtime_str,
                    "group": group,
                    "reserved_at": stamp_epoch,
                    "waiters": waiters,
                },
            )
            try:
                result = callback()
            finally:
                if self._is_releasable(runtime):
                    atomic_json_write(
                        self.state_file,
                        {
                            "source": self.source_id,
                            "runtime_dir": None,
                            "released_at": time.time(),
                            "waiters": waiters,
                        },
                    )
            return result

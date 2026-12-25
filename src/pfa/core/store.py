"""Single-machine SQLite WAL 10-table state store for durable multi-order coordination.

No network, model, or messaging calls ever happen inside this store.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any
import uuid

from pfa.core.calendar_utils import aware, stamp
from pfa.core.security import content_hash, ensure_private_dir, reject_symlinks


class CoordinationError(RuntimeError):
    """Raised on invalid state transitions, lock errors, or store invariants."""


VALID_STATES = frozenset(
    {
        "submitted",
        "pending_authorization",
        "intake_review",
        "internal_handoff",
        "awaiting_summary_confirm",
        "activating",
        "tracking",
        "paused",
        "receipt_closeout",
        "completed",
        "withdrawn",
    }
)

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "submitted": frozenset({"pending_authorization", "intake_review", "withdrawn"}),
    "pending_authorization": frozenset({"intake_review", "withdrawn"}),
    "intake_review": frozenset({"internal_handoff", "withdrawn"}),
    "internal_handoff": frozenset({"awaiting_summary_confirm", "paused", "withdrawn"}),
    "awaiting_summary_confirm": frozenset({"internal_handoff", "activating", "paused", "withdrawn"}),
    "activating": frozenset({"tracking", "awaiting_summary_confirm", "paused", "withdrawn"}),
    "tracking": frozenset({"paused", "receipt_closeout", "withdrawn"}),
    "paused": frozenset({"internal_handoff", "awaiting_summary_confirm", "tracking", "withdrawn"}),
    "receipt_closeout": frozenset({"completed", "tracking", "paused"}),
    "completed": frozenset(),
    "withdrawn": frozenset(),
}

JSON_COLUMNS = {
    "fields_json": "fields",
    "authorization_json": "authorization",
    "readiness_json": "readiness",
    "payload_json": "payload",
    "candidate_json": "candidates",
    "receipt_json": "receipt",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS applications(
  record_id TEXT PRIMARY KEY,
  request_id TEXT UNIQUE,
  fields_json TEXT NOT NULL,
  input_hash TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1,
  creator_id TEXT,
  authorized INTEGER NOT NULL DEFAULT 0,
  authorization_json TEXT NOT NULL,
  state TEXT NOT NULL,
  buyer_id TEXT,
  chat_id TEXT,
  group_key TEXT,
  summary TEXT,
  summary_version TEXT,
  summary_hash TEXT,
  readiness_json TEXT NOT NULL DEFAULT '{}',
  confirmed_by TEXT,
  confirmed_hash TEXT,
  confirmed_message_id TEXT,
  confirmed_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  activated_at TEXT,
  technical_status TEXT NOT NULL DEFAULT 'not_started',
  last_error TEXT,
  resume_state TEXT
);
CREATE TABLE IF NOT EXISTS application_history(
  id INTEGER PRIMARY KEY,
  record_id TEXT NOT NULL REFERENCES applications(record_id),
  version INTEGER NOT NULL,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS message_routes(
  message_id TEXT PRIMARY KEY,
  record_id TEXT NOT NULL REFERENCES applications(record_id),
  chat_id TEXT NOT NULL,
  sender_id TEXT,
  purpose TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox(
  message_id TEXT PRIMARY KEY,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL,
  record_id TEXT,
  candidate_json TEXT NOT NULL,
  reason TEXT NOT NULL,
  received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY,
  dedup_key TEXT NOT NULL UNIQUE,
  record_id TEXT REFERENCES applications(record_id),
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL,
  available_at TEXT NOT NULL,
  lease_token TEXT,
  lease_until TEXT,
  last_error TEXT,
  receipt_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_due ON tasks(status, available_at);
CREATE TABLE IF NOT EXISTS dual_actions(
  action_id TEXT PRIMARY KEY,
  payload_hash TEXT NOT NULL,
  target TEXT NOT NULL,
  status TEXT NOT NULL,
  owner_role TEXT NOT NULL,
  lease_epoch INTEGER NOT NULL,
  receipt_json TEXT
);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY,
  dedup_key TEXT NOT NULL UNIQUE,
  record_id TEXT REFERENCES applications(record_id),
  purpose TEXT NOT NULL,
  recipient_id TEXT NOT NULL,
  chat_id TEXT,
  body TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  application_version INTEGER,
  status TEXT NOT NULL DEFAULT 'pending',
  available_at TEXT NOT NULL,
  lease_token TEXT,
  lease_until TEXT,
  submitted_at TEXT,
  message_id TEXT,
  receipt_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(status, available_at);
CREATE TABLE IF NOT EXISTS groups(
  group_key TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  exact_name TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  verified INTEGER NOT NULL,
  enabled INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(source, exact_name)
);
CREATE TABLE IF NOT EXISTS daily_digests(
  digest_date TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  claimed_at TEXT NOT NULL,
  outbox_id INTEGER REFERENCES outbox(id),
  completed_at TEXT
);
"""


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    result = dict(row)
    for src, dst in JSON_COLUMNS.items():
        if src in result:
            raw = result.pop(src)
            result[dst] = json.loads(raw) if raw is not None else None
    if "authorized" in result:
        result["authorized"] = bool(result["authorized"])
    if "verified" in result:
        result["verified"] = bool(result["verified"])
    if "enabled" in result:
        result["enabled"] = bool(result["enabled"])
    return result


class CoordinatorStore:
    """Durable SQLite WAL store with owner-private 0700/0600 enforcement."""

    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        if not self.path.is_absolute():
            raise CoordinationError("absolute_database_path_required")
        reject_symlinks(self.path)
        ensure_private_dir(self.path.parent)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        if hasattr(os, "getuid") and self.path.stat().st_uid != os.getuid():
            raise CoordinationError("database_owner_mismatch")
        self.path.chmod(0o600)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, timeout=15, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)
        with self._tx() as cur:
            cur.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', '1')")

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def __enter__(self) -> "CoordinatorStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def _tx(self):
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                yield cur
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    # --- Meta ---
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._tx() as cur:
            cur.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # --- Applications ---
    def upsert_application(
        self,
        *,
        record_id: str,
        request_id: str,
        fields: dict[str, Any],
        creator_id: str | None,
        authorized: bool,
        authorization_meta: dict[str, Any],
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        ts = stamp(now)
        in_hash = content_hash(fields)
        with self._tx() as cur:
            existing = _row_to_dict(cur.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())
            if existing is None:
                initial_state = "intake_review" if authorized else "pending_authorization"
                cur.execute(
                    """
                    INSERT INTO applications(
                        record_id, request_id, fields_json, input_hash, version,
                        creator_id, authorized, authorization_json, state,
                        buyer_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record_id,
                        request_id,
                        json.dumps(fields, ensure_ascii=False, sort_keys=True),
                        in_hash,
                        creator_id,
                        1 if authorized else 0,
                        json.dumps(authorization_meta, ensure_ascii=False, sort_keys=True),
                        initial_state,
                        fields.get("buyer_id") or None,
                        ts,
                        ts,
                    ),
                )
                cur.execute(
                    "INSERT INTO application_history(record_id, version, kind, payload_json, created_at) VALUES(?, 1, 'created', ?, ?)",
                    (record_id, json.dumps({"state": initial_state, "input_hash": in_hash}), ts),
                )
            elif existing["input_hash"] != in_hash:
                next_ver = existing["version"] + 1
                # Scope/business input changed: invalidate old summary confirmation until re-verified.
                cur.execute(
                    """
                    UPDATE applications
                    SET fields_json=?, input_hash=?, version=?, buyer_id=?,
                        confirmed_by=NULL, confirmed_hash=NULL, confirmed_message_id=NULL, confirmed_at=NULL,
                        updated_at=?
                    WHERE record_id=?
                    """,
                    (
                        json.dumps(fields, ensure_ascii=False, sort_keys=True),
                        in_hash,
                        next_ver,
                        fields.get("buyer_id") or existing["buyer_id"],
                        ts,
                        record_id,
                    ),
                )
                cur.execute(
                    "INSERT INTO application_history(record_id, version, kind, payload_json, created_at) VALUES(?, ?, 'input_changed', ?, ?)",
                    (
                        record_id,
                        next_ver,
                        json.dumps({"old_hash": existing["input_hash"], "new_hash": in_hash}),
                        ts,
                    ),
                )
            return _row_to_dict(cur.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())  # type: ignore[return-value]

    def get_application(self, record_id: str) -> dict[str, Any] | None:
        return _row_to_dict(self.conn.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())

    def get_application_by_request_id(self, request_id: str) -> dict[str, Any] | None:
        return _row_to_dict(self.conn.execute("SELECT * FROM applications WHERE request_id=?", (request_id,)).fetchone())

    def list_applications(self, states: Iterable[str] | None = None) -> list[dict[str, Any]]:
        if states is None:
            rows = self.conn.execute("SELECT * FROM applications ORDER BY created_at, record_id").fetchall()
        else:
            state_list = list(states)
            if not state_list:
                return []
            placeholders = ",".join("?" for _ in state_list)
            rows = self.conn.execute(
                f"SELECT * FROM applications WHERE state IN ({placeholders}) ORDER BY created_at, record_id",
                state_list,
            ).fetchall()
        return [_row_to_dict(r) for r in rows]  # type: ignore[misc]

    def transition_state(
        self,
        record_id: str,
        new_state: str,
        *,
        reason: str,
        actor: str,
        extra_updates: dict[str, Any] | None = None,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        if new_state not in VALID_STATES:
            raise CoordinationError(f"invalid_state:{new_state}")
        ts = stamp(now)
        with self._tx() as cur:
            app = _row_to_dict(cur.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())
            if app is None:
                raise CoordinationError(f"application_not_found:{record_id}")
            old_state = app["state"]
            if old_state != new_state and new_state not in ALLOWED_TRANSITIONS.get(old_state, frozenset()):
                raise CoordinationError(f"illegal_transition:{old_state}->{new_state}")
            updates: dict[str, Any] = {"state": new_state, "updated_at": ts}
            if new_state == "paused" and old_state != "paused":
                updates["resume_state"] = old_state
            if new_state == "tracking" and not app.get("activated_at"):
                updates["activated_at"] = ts
            if extra_updates:
                allowed_cols = {"buyer_id", "chat_id", "group_key", "technical_status", "last_error", "resume_state"}
                for k, v in extra_updates.items():
                    if k not in allowed_cols:
                        raise CoordinationError(f"unsupported_update_column:{k}")
                    updates[k] = v
            set_clause = ", ".join(f"{k}=?" for k in updates)
            cur.execute(f"UPDATE applications SET {set_clause} WHERE record_id=?", (*updates.values(), record_id))
            cur.execute(
                "INSERT INTO application_history(record_id, version, kind, payload_json, created_at) VALUES(?, ?, 'state_transition', ?, ?)",
                (
                    record_id,
                    app["version"],
                    json.dumps({"from": old_state, "to": new_state, "reason": reason, "actor": actor}, ensure_ascii=False),
                    ts,
                ),
            )
            return _row_to_dict(cur.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())  # type: ignore[return-value]

    def set_readiness(
        self,
        record_id: str,
        readiness: dict[str, dict[str, Any]],
        *,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        ts = stamp(now)
        with self._tx() as cur:
            app = _row_to_dict(cur.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())
            if app is None:
                raise CoordinationError(f"application_not_found:{record_id}")
            merged = dict(app.get("readiness") or {})
            merged.update(readiness)
            cur.execute(
                "UPDATE applications SET readiness_json=?, updated_at=? WHERE record_id=?",
                (json.dumps(merged, ensure_ascii=False, sort_keys=True), ts, record_id),
            )
            return _row_to_dict(cur.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())  # type: ignore[return-value]

    def save_summary(
        self,
        record_id: str,
        *,
        summary: str,
        summary_version: str,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        ts = stamp(now)
        s_hash = content_hash(summary)
        with self._tx() as cur:
            app = _row_to_dict(cur.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())
            if app is None:
                raise CoordinationError(f"application_not_found:{record_id}")
            cur.execute(
                """
                UPDATE applications
                SET summary=?, summary_version=?, summary_hash=?,
                    confirmed_by=NULL, confirmed_hash=NULL, confirmed_message_id=NULL, confirmed_at=NULL,
                    updated_at=?
                WHERE record_id=?
                """,
                (summary, summary_version, s_hash, ts, record_id),
            )
            cur.execute(
                "INSERT INTO application_history(record_id, version, kind, payload_json, created_at) VALUES(?, ?, 'summary_published', ?, ?)",
                (record_id, app["version"], json.dumps({"summary_version": summary_version, "summary_hash": s_hash}), ts),
            )
            return _row_to_dict(cur.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())  # type: ignore[return-value]

    def confirm_summary(
        self,
        record_id: str,
        *,
        confirmed_by: str,
        expected_summary_hash: str,
        confirmed_message_id: str,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        ts = stamp(now)
        with self._tx() as cur:
            app = _row_to_dict(cur.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())
            if app is None:
                raise CoordinationError(f"application_not_found:{record_id}")
            if not app.get("summary_hash") or app["summary_hash"] != expected_summary_hash:
                raise CoordinationError("summary_hash_mismatch_or_expired")
            cur.execute(
                """
                UPDATE applications
                SET confirmed_by=?, confirmed_hash=?, confirmed_message_id=?, confirmed_at=?, updated_at=?
                WHERE record_id=?
                """,
                (confirmed_by, expected_summary_hash, confirmed_message_id, ts, ts, record_id),
            )
            cur.execute(
                "INSERT INTO application_history(record_id, version, kind, payload_json, created_at) VALUES(?, ?, 'summary_confirmed', ?, ?)",
                (
                    record_id,
                    app["version"],
                    json.dumps(
                        {
                            "confirmed_by": confirmed_by,
                            "summary_hash": expected_summary_hash,
                            "message_id": confirmed_message_id,
                        }
                    ),
                    ts,
                ),
            )
            return _row_to_dict(cur.execute("SELECT * FROM applications WHERE record_id=?", (record_id,)).fetchone())  # type: ignore[return-value]

    # --- Groups ---
    def register_group(
        self,
        *,
        group_key: str,
        source: str,
        exact_name: str,
        payload: dict[str, Any],
        verified: bool,
        enabled: bool,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        ts = stamp(now)
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO groups(group_key, source, exact_name, payload_json, verified, enabled, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(group_key) DO UPDATE SET
                    payload_json=excluded.payload_json,
                    verified=excluded.verified,
                    enabled=excluded.enabled,
                    updated_at=excluded.updated_at
                """,
                (group_key, source, exact_name, json.dumps(payload, ensure_ascii=False), int(verified), int(enabled), ts, ts),
            )
            return _row_to_dict(cur.execute("SELECT * FROM groups WHERE group_key=?", (group_key,)).fetchone())  # type: ignore[return-value]

    def get_group(self, group_key: str) -> dict[str, Any] | None:
        return _row_to_dict(self.conn.execute("SELECT * FROM groups WHERE group_key=?", (group_key,)).fetchone())

    # --- Routing & Inbox ---
    def register_route(
        self,
        *,
        message_id: str,
        record_id: str,
        chat_id: str,
        sender_id: str | None,
        purpose: str,
        now: datetime | str | None = None,
    ) -> None:
        ts = stamp(now)
        with self._tx() as cur:
            cur.execute(
                "INSERT OR IGNORE INTO message_routes(message_id, record_id, chat_id, sender_id, purpose, created_at) VALUES(?, ?, ?, ?, ?, ?)",
                (message_id, record_id, chat_id, sender_id, purpose, ts),
            )

    def lookup_route(self, message_id: str) -> dict[str, Any] | None:
        return _row_to_dict(self.conn.execute("SELECT * FROM message_routes WHERE message_id=?", (message_id,)).fetchone())

    def record_inbox(
        self,
        *,
        message_id: str,
        payload: dict[str, Any],
        status: str,
        record_id: str | None = None,
        candidates: list[str] | tuple[str, ...] = (),
        reason: str = "",
        now: datetime | str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Insert an inbox message idempotently; returns (inserted, row)."""
        ts = stamp(now)
        with self._tx() as cur:
            existing = _row_to_dict(cur.execute("SELECT * FROM inbox WHERE message_id=?", (message_id,)).fetchone())
            if existing is not None:
                return False, existing
            cur.execute(
                "INSERT INTO inbox(message_id, payload_json, status, record_id, candidate_json, reason, received_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    message_id,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    status,
                    record_id,
                    json.dumps(list(candidates)),
                    reason,
                    ts,
                ),
            )
            row = _row_to_dict(cur.execute("SELECT * FROM inbox WHERE message_id=?", (message_id,)).fetchone())
            return True, row  # type: ignore[return-value]

    # --- Tasks (lease-based queue) ---
    def enqueue_task(
        self,
        *,
        dedup_key: str,
        kind: str,
        payload: dict[str, Any],
        record_id: str | None = None,
        max_attempts: int = 3,
        available_at: datetime | str | None = None,
        now: datetime | str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        ts = stamp(now)
        avail = stamp(available_at) if available_at is not None else ts
        with self._tx() as cur:
            existing = _row_to_dict(cur.execute("SELECT * FROM tasks WHERE dedup_key=?", (dedup_key,)).fetchone())
            if existing is not None:
                return False, existing
            cur.execute(
                """
                INSERT INTO tasks(dedup_key, record_id, kind, payload_json, status, attempts, max_attempts, available_at, created_at, updated_at)
                VALUES(?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                """,
                (dedup_key, record_id, kind, json.dumps(payload, ensure_ascii=False, sort_keys=True), max_attempts, avail, ts, ts),
            )
            row = _row_to_dict(cur.execute("SELECT * FROM tasks WHERE dedup_key=?", (dedup_key,)).fetchone())
            return True, row  # type: ignore[return-value]

    def claim_due_tasks(
        self,
        *,
        now: datetime | str | None = None,
        lease_seconds: int = 60,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        current = aware(now)
        ts = stamp(current)
        lease_until = stamp(current + timedelta(seconds=lease_seconds))
        token = uuid.uuid4().hex
        with self._tx() as cur:
            rows = cur.execute(
                """
                SELECT id FROM tasks
                WHERE (status='pending' AND available_at<=?)
                   OR (status='leased' AND lease_until<=?)
                ORDER BY available_at, id
                LIMIT ?
                """,
                (ts, ts, limit),
            ).fetchall()
            claimed: list[dict[str, Any]] = []
            for row in rows:
                cur.execute(
                    "UPDATE tasks SET status='leased', attempts=attempts+1, lease_token=?, lease_until=?, updated_at=? WHERE id=?",
                    (token, lease_until, ts, row["id"]),
                )
                claimed.append(_row_to_dict(cur.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()))  # type: ignore[arg-type]
            return claimed

    def complete_task(self, task_id: int, receipt: dict[str, Any], *, now: datetime | str | None = None) -> None:
        ts = stamp(now)
        with self._tx() as cur:
            cur.execute(
                "UPDATE tasks SET status='done', receipt_json=?, lease_token=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                (json.dumps(receipt, ensure_ascii=False), ts, task_id),
            )

    def fail_task(
        self,
        task_id: int,
        error: str,
        *,
        retry_delay_seconds: int = 30,
        now: datetime | str | None = None,
    ) -> str:
        current = aware(now)
        ts = stamp(current)
        with self._tx() as cur:
            task = _row_to_dict(cur.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
            if task is None:
                raise CoordinationError(f"task_not_found:{task_id}")
            if task["attempts"] >= task["max_attempts"]:
                next_status = "failed"
                next_avail = ts
            else:
                next_status = "pending"
                next_avail = stamp(current + timedelta(seconds=retry_delay_seconds))
            cur.execute(
                "UPDATE tasks SET status=?, last_error=?, available_at=?, lease_token=NULL, lease_until=NULL, updated_at=? WHERE id=?",
                (next_status, error, next_avail, ts, task_id),
            )
            return next_status

    # --- Outbox (unknown-result safe) ---
    def enqueue_outbox(
        self,
        *,
        dedup_key: str,
        purpose: str,
        recipient_id: str,
        body: str,
        payload: dict[str, Any],
        record_id: str | None = None,
        chat_id: str | None = None,
        application_version: int | None = None,
        available_at: datetime | str | None = None,
        now: datetime | str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        ts = stamp(now)
        avail = stamp(available_at) if available_at is not None else ts
        fp = content_hash({"purpose": purpose, "recipient_id": recipient_id, "chat_id": chat_id, "body": body})
        with self._tx() as cur:
            existing = _row_to_dict(cur.execute("SELECT * FROM outbox WHERE dedup_key=?", (dedup_key,)).fetchone())
            if existing is not None:
                return False, existing
            cur.execute(
                """
                INSERT INTO outbox(
                    dedup_key, record_id, purpose, recipient_id, chat_id, body,
                    payload_json, fingerprint, application_version, status,
                    available_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (
                    dedup_key,
                    record_id,
                    purpose,
                    recipient_id,
                    chat_id,
                    body,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    fp,
                    application_version,
                    avail,
                    ts,
                    ts,
                ),
            )
            row = _row_to_dict(cur.execute("SELECT * FROM outbox WHERE dedup_key=?", (dedup_key,)).fetchone())
            return True, row  # type: ignore[return-value]

    def mark_outbox_submitting(self, outbox_id: int, *, now: datetime | str | None = None) -> dict[str, Any]:
        """Persist cross-boundary marker BEFORE external transmission. Cannot re-enter from uncertain/sent."""
        ts = stamp(now)
        with self._tx() as cur:
            row = _row_to_dict(cur.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone())
            if row is None:
                raise CoordinationError(f"outbox_not_found:{outbox_id}")
            if row["status"] not in {"pending", "leased"}:
                raise CoordinationError(f"outbox_not_submittable:{row['status']}")
            cur.execute(
                "UPDATE outbox SET status='submitting', submitted_at=?, updated_at=? WHERE id=?",
                (ts, ts, outbox_id),
            )
            return _row_to_dict(cur.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone())  # type: ignore[return-value]

    def mark_outbox_sent(
        self,
        outbox_id: int,
        *,
        message_id: str,
        receipt: dict[str, Any],
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        ts = stamp(now)
        with self._tx() as cur:
            cur.execute(
                "UPDATE outbox SET status='sent', message_id=?, receipt_json=?, updated_at=? WHERE id=?",
                (message_id, json.dumps(receipt, ensure_ascii=False), ts, outbox_id),
            )
            return _row_to_dict(cur.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone())  # type: ignore[return-value]

    def mark_outbox_uncertain(
        self,
        outbox_id: int,
        *,
        error: str,
        now: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Freeze send record as uncertain; automatic retries are strictly prohibited."""
        ts = stamp(now)
        with self._tx() as cur:
            cur.execute(
                "UPDATE outbox SET status='uncertain', receipt_json=?, updated_at=? WHERE id=?",
                (json.dumps({"error": error, "requires_readback": True}, ensure_ascii=False), ts, outbox_id),
            )
            return _row_to_dict(cur.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone())  # type: ignore[return-value]

    def cancel_pending_outbox(self, outbox_id: int, *, reason: str, now: datetime | str | None = None) -> bool:
        ts = stamp(now)
        with self._tx() as cur:
            row = _row_to_dict(cur.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone())
            if row is None or row["status"] != "pending":
                return False
            cur.execute(
                "UPDATE outbox SET status='cancelled', receipt_json=?, updated_at=? WHERE id=?",
                (json.dumps({"cancelled_reason": reason}, ensure_ascii=False), ts, outbox_id),
            )
            return True

    def get_outbox(self, outbox_id: int) -> dict[str, Any] | None:
        return _row_to_dict(self.conn.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone())

    # --- Daily Digests ---
    def claim_daily_digest(self, digest_date: str, *, now: datetime | str | None = None) -> bool:
        ts = stamp(now)
        with self._tx() as cur:
            existing = cur.execute("SELECT * FROM daily_digests WHERE digest_date=?", (digest_date,)).fetchone()
            if existing is not None:
                return False
            cur.execute(
                "INSERT INTO daily_digests(digest_date, status, claimed_at) VALUES(?, 'claimed', ?)",
                (digest_date, ts),
            )
            return True

    def complete_daily_digest(
        self,
        digest_date: str,
        *,
        outbox_id: int | None = None,
        status: str = "completed",
        now: datetime | str | None = None,
    ) -> None:
        ts = stamp(now)
        with self._tx() as cur:
            cur.execute(
                "UPDATE daily_digests SET status=?, outbox_id=?, completed_at=? WHERE digest_date=?",
                (status, outbox_id, ts, digest_date),
            )

    def last_completed_digest_date(self) -> str | None:
        row = self.conn.execute(
            "SELECT digest_date FROM daily_digests WHERE status IN ('completed', 'skipped_empty') ORDER BY digest_date DESC LIMIT 1"
        ).fetchone()
        return row["digest_date"] if row else None

    # --- Dual Actions ---
    def record_dual_action(
        self,
        *,
        action_id: str,
        payload_hash: str,
        target: str,
        owner_role: str,
        lease_epoch: int,
        status: str = "recorded",
        receipt: dict[str, Any] | None = None,
    ) -> None:
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO dual_actions(action_id, payload_hash, target, status, owner_role, lease_epoch, receipt_json)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    action_id,
                    payload_hash,
                    target,
                    status,
                    owner_role,
                    lease_epoch,
                    json.dumps(receipt, ensure_ascii=False) if receipt is not None else None,
                ),
            )

"""Online 4-table ledger abstraction with configurable field mapping and pre/post readback."""
from __future__ import annotations

from abc import ABC, abstractmethod
from copy import deepcopy
import json
from pathlib import Path
import subprocess
from typing import Any
import uuid

from pfa.core.config import DEFAULT_FIELD_MAP
from pfa.core.security import IdentityPolicy, atomic_json_write, read_json


class LedgerError(RuntimeError):
    """Raised on ledger read/write/readback failure."""


class LedgerAdapter(ABC):
    """Four-table procurement tracking ledger interface (intake, main, contacts, details)."""

    def __init__(self, field_map: dict[str, dict[str, str]] | None = None) -> None:
        self.field_map = {k: dict(v) for k, v in DEFAULT_FIELD_MAP.items()}
        if field_map:
            for table, mapping in field_map.items():
                self.field_map.setdefault(table, {}).update(mapping)

    def map_field(self, table: str, logical_key: str) -> str:
        return self.field_map.get(table, {}).get(logical_key, logical_key)

    @abstractmethod
    def list_records(self, table: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def get_record(self, table: str, record_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    @abstractmethod
    def create_record(self, table: str, fields: dict[str, Any], *, created_by: str | None = None) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def update_record(self, table: str, record_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def find_by_field(self, table: str, field_name: str, value: Any) -> list[dict[str, Any]]:
        raise NotImplementedError

    def verified_update(self, table: str, record_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Update fields and immediately read back to verify persistence."""
        self.update_record(table, record_id, patch)
        after = self.get_record(table, record_id)
        if after is None:
            raise LedgerError(f"readback_missing:{table}:{record_id}")
        for key, expected in patch.items():
            if after["fields"].get(key) != expected:
                raise LedgerError(f"readback_mismatch:{table}:{record_id}:{key}")
        return after


class InMemoryLedgerAdapter(LedgerAdapter):
    """Zero-dependency local 4-table ledger (optionally persisted to a private JSON file)."""

    def __init__(
        self,
        *,
        persist_path: str | Path | None = None,
        field_map: dict[str, dict[str, str]] | None = None,
    ) -> None:
        super().__init__(field_map=field_map)
        self.persist_path = Path(persist_path) if persist_path else None
        self._tables: dict[str, dict[str, dict[str, Any]]] = {
            "intake": {},
            "main": {},
            "contacts": {},
            "details": {},
        }
        if self.persist_path and self.persist_path.exists():
            loaded = read_json(self.persist_path)
            if isinstance(loaded, dict):
                for t in self._tables:
                    self._tables[t] = dict(loaded.get(t) or {})

    def _flush(self) -> None:
        if self.persist_path is not None:
            atomic_json_write(self.persist_path, self._tables)

    def _check_table(self, table: str) -> dict[str, dict[str, Any]]:
        if table not in self._tables:
            raise LedgerError(f"unknown_table:{table}")
        return self._tables[table]

    def list_records(self, table: str) -> list[dict[str, Any]]:
        return [deepcopy(rec) for rec in self._check_table(table).values()]

    def get_record(self, table: str, record_id: str) -> dict[str, Any] | None:
        rec = self._check_table(table).get(record_id)
        return deepcopy(rec) if rec is not None else None

    def create_record(self, table: str, fields: dict[str, Any], *, created_by: str | None = None) -> dict[str, Any]:
        store = self._check_table(table)
        rec_id = f"rec_{table}_{uuid.uuid4().hex[:10]}"
        record = {"record_id": rec_id, "created_by": created_by, "fields": deepcopy(fields)}
        store[rec_id] = record
        self._flush()
        return deepcopy(record)

    def update_record(self, table: str, record_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        store = self._check_table(table)
        if record_id not in store:
            raise LedgerError(f"record_not_found:{table}:{record_id}")
        store[record_id]["fields"].update(deepcopy(fields))
        self._flush()
        return deepcopy(store[record_id])

    def find_by_field(self, table: str, field_name: str, value: Any) -> list[dict[str, Any]]:
        return [
            deepcopy(rec)
            for rec in self._check_table(table).values()
            if rec["fields"].get(field_name) == value
        ]


class FeishuLarkCLIAdapter(LedgerAdapter):
    """Reference adapter for Feishu/Lark Bitable via dedicated-profile lark-cli.

    Always verifies that the configured profile maps to the pinned app_id and
    never falls back to the CLI default profile.
    """

    def __init__(
        self,
        *,
        identity: IdentityPolicy,
        base_token: str,
        tables: dict[str, str],
        cli_binary: str = "lark-cli",
        field_map: dict[str, dict[str, str]] | None = None,
    ) -> None:
        super().__init__(field_map=field_map)
        self.identity = identity
        self.base_token = base_token
        self.tables = dict(tables)
        self.cli_binary = cli_binary

    def verify_cli_identity(self) -> None:
        proc = subprocess.run(
            [self.cli_binary, "config", "show", "--profile", self.identity.profile, "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise LedgerError(f"lark_cli_identity_check_failed:{proc.stderr.strip()}")
        info = json.loads(proc.stdout)
        self.identity.verify_runtime_binding(
            app_id=str(info.get("appId", "")),
            profile=str(info.get("profile", self.identity.profile)),
        )

    def _run(self, args: list[str]) -> dict[str, Any]:
        self.verify_cli_identity()
        cmd = [self.cli_binary, *args, "--profile", self.identity.profile, "--as", "user"]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise LedgerError(f"lark_cli_error:{proc.stderr.strip()}")
        return json.loads(proc.stdout)

    def _table_id(self, table: str) -> str:
        tid = self.tables.get(table)
        if not tid:
            raise LedgerError(f"unmapped_table:{table}")
        return tid

    def list_records(self, table: str) -> list[dict[str, Any]]:
        data = self._run(["base", "+record-list", "--base-token", self.base_token, "--table-id", self._table_id(table)])
        return list(data.get("items") or [])

    def get_record(self, table: str, record_id: str) -> dict[str, Any] | None:
        data = self._run(
            [
                "base",
                "+record-get",
                "--base-token",
                self.base_token,
                "--table-id",
                self._table_id(table),
                "--record-id",
                record_id,
            ]
        )
        return data.get("record")

    def create_record(self, table: str, fields: dict[str, Any], *, created_by: str | None = None) -> dict[str, Any]:
        data = self._run(
            [
                "base",
                "+record-create",
                "--base-token",
                self.base_token,
                "--table-id",
                self._table_id(table),
                "--fields",
                json.dumps(fields, ensure_ascii=False),
            ]
        )
        return data["record"]

    def update_record(self, table: str, record_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        data = self._run(
            [
                "base",
                "+record-update",
                "--base-token",
                self.base_token,
                "--table-id",
                self._table_id(table),
                "--record-id",
                record_id,
                "--fields",
                json.dumps(fields, ensure_ascii=False),
            ]
        )
        return data["record"]

    def find_by_field(self, table: str, field_name: str, value: Any) -> list[dict[str, Any]]:
        return [r for r in self.list_records(table) if r.get("fields", {}).get(field_name) == value]

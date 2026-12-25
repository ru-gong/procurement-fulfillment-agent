"""Fail-closed filesystem, cryptographic hashing, secret hygiene, and pinned bot identity policy."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
from typing import Any


class SecurityError(RuntimeError):
    """Raised when a fail-closed security invariant is violated."""


def content_hash(value: Any) -> str:
    """Compute a stable SHA-256 hex digest for strings or canonical JSON structures."""
    if isinstance(value, str):
        raw = value.encode("utf-8")
    elif isinstance(value, bytes):
        raw = value
    else:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


OS_ROOT_ALIASES = frozenset({Path("/var"), Path("/tmp"), Path("/etc")})


def reject_symlinks(path: Path) -> None:
    """Reject any symlink on the target path or any non-OS-root parent component."""
    for part in (path, *path.parents):
        if part in OS_ROOT_ALIASES:
            continue
        if part.is_symlink():
            raise SecurityError(f"symlink_rejected:{part}")


def ensure_private_dir(path: str | Path) -> Path:
    """Create and validate an owner-only (0700) non-symlink absolute directory."""
    target = Path(path)
    if not target.is_absolute():
        target = target.resolve()
    reject_symlinks(target)
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = target.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise SecurityError("unsafe_private_dir")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise SecurityError("private_dir_owner_mismatch")
    if info.st_mode & 0o077:
        target.chmod(0o700)
        info = target.lstat()
        if info.st_mode & 0o077:
            raise SecurityError("private_dir_mode_unsafe")
    return target


def ensure_private_file(path: str | Path, *, allow_missing: bool = False) -> Path:
    """Validate an owner-only (0600) non-symlink regular file."""
    target = Path(path)
    if not target.is_absolute():
        target = target.resolve()
    reject_symlinks(target)
    if not target.exists():
        if allow_missing:
            return target
        raise SecurityError("private_file_missing")
    info = target.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise SecurityError("unsafe_private_file")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise SecurityError("private_file_owner_mismatch")
    if info.st_mode & 0o077:
        raise SecurityError("private_file_requires_0600")
    return target


def atomic_json_write(path: str | Path, payload: Any) -> Path:
    """Atomically write JSON with 0600 mode, file fsync, rename, and parent dir fsync."""
    target = Path(path)
    if not target.is_absolute():
        target = target.resolve()
    ensure_private_dir(target.parent)
    reject_symlinks(target)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        dir_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return target


def read_json(path: str | Path, default: Any = None) -> Any:
    """Read UTF-8 JSON if present; return default when missing."""
    target = Path(path)
    if not target.exists():
        return default
    reject_symlinks(target)
    return json.loads(target.read_text(encoding="utf-8"))


def load_secret_file(path: str | Path) -> str:
    """Load a single-line API key from an owner-only 0600 regular file with TOCTOU inode check."""
    target = ensure_private_file(path, allow_missing=False)
    info = target.lstat()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags)
    owned_by_stream = False
    try:
        verified = os.fstat(fd)
        if verified.st_ino != info.st_ino or verified.st_dev != info.st_dev:
            raise SecurityError("secret_file_changed_during_open")
        if verified.st_mode & 0o077:
            raise SecurityError("secret_file_requires_0600")
        owned_by_stream = True
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            secret = handle.read().strip()
    finally:
        if not owned_by_stream:
            try:
                os.close(fd)
            except OSError:
                pass
    if not secret or "\n" in secret or "\r" in secret or len(secret) > 4096:
        raise SecurityError("invalid_secret_value")
    return secret


@dataclass(frozen=True)
class IdentityPolicy:
    """Locally pinned identity for the dedicated internal collaboration bot.

    Never accepts app/profile/bot switches from chat text or model output.
    """

    app_id: str
    profile: str
    bot_open_id: str
    owner_id: str
    owner_chat_id: str
    authorized_submitters: tuple[str, ...] = field(default_factory=tuple)
    forbidden_app_ids: tuple[str, ...] = field(default_factory=tuple)
    forbidden_profiles: tuple[str, ...] = field(default_factory=tuple)

    def validate_startup(self) -> None:
        if not self.app_id or not self.profile or not self.bot_open_id:
            raise SecurityError("dedicated_bot_identity_incomplete")
        if self.app_id in self.forbidden_app_ids:
            raise SecurityError("forbidden_legacy_app_id")
        if self.profile in self.forbidden_profiles:
            raise SecurityError("forbidden_legacy_profile")
        if not self.owner_id or not self.owner_chat_id:
            raise SecurityError("owner_identity_incomplete")

    def verify_runtime_binding(self, *, app_id: str, profile: str, bot_open_id: str | None = None) -> None:
        self.validate_startup()
        if app_id != self.app_id or app_id in self.forbidden_app_ids:
            raise SecurityError(f"app_id_mismatch:expected={self.app_id},actual={app_id}")
        if profile != self.profile or profile in self.forbidden_profiles:
            raise SecurityError(f"profile_mismatch:expected={self.profile},actual={profile}")
        if bot_open_id is not None and bot_open_id != self.bot_open_id:
            raise SecurityError(f"bot_open_id_mismatch:expected={self.bot_open_id},actual={bot_open_id}")

    def is_authorized_submitter(self, submitter_id: str | None) -> bool:
        if not submitter_id:
            return False
        allowed = set(self.authorized_submitters) | {self.owner_id}
        return submitter_id in allowed

    def is_owner_p2p(self, *, sender_id: str | None, chat_id: str | None, chat_type: str | None = "p2p") -> bool:
        return (
            chat_type == "p2p"
            and bool(sender_id)
            and sender_id == self.owner_id
            and bool(chat_id)
            and chat_id == self.owner_chat_id
        )

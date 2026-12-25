"""Zero-dependency CLI entrypoint for Procurement Fulfillment Agent (pfa)."""
from __future__ import annotations

import argparse
import json
import sys

from pfa.core.config import load_config
from pfa.core.store import CoordinatorStore


def cmd_check_config(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, require_private=args.require_private)
    print(
        json.dumps(
            {
                "ok": True,
                "timezone": cfg.timezone,
                "runtime_dir": str(cfg.runtime_dir),
                "app_id": cfg.identity.app_id,
                "profile": cfg.identity.profile,
                "require_human_supplier_approval": cfg.policy.require_human_supplier_approval,
                "allow_auto_resend_on_unknown": cfg.policy.allow_auto_resend_on_unknown,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    with CoordinatorStore(cfg.db_path) as store:
        apps = store.list_applications()
        summary = [
            {
                "record_id": a["record_id"],
                "request_id": a["request_id"],
                "state": a["state"],
                "version": a["version"],
                "group_name": a["fields"].get("group_name"),
            }
            for a in apps
        ]
    print(json.dumps({"ok": True, "application_count": len(summary), "applications": summary}, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pfa", description="Procurement Fulfillment Agent CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check-config", help="Validate a configuration file fail-closed")
    p_check.add_argument("--config", required=True, help="Path to config JSON")
    p_check.add_argument("--require-private", action="store_true", help="Require 0600 file permissions")
    p_check.set_defaults(func=cmd_check_config)

    p_status = sub.add_parser("status", help="Show local SQLite coordinator application summary")
    p_status.add_argument("--config", required=True, help="Path to config JSON")
    p_status.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())

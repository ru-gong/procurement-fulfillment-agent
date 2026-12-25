#!/usr/bin/env python3
"""Pre-release desensitization & leak audit scanner for open-source distribution.

Checks all tracked/text files in the repository for:
  - Private LAN IPv4 addresses (192.168.x.x, 10.x.x.x, 172.16-31.x.x)
  - Hardcoded personal home or mount paths (/Users/<name>, /home/<name>, /Volumes/<name>)
  - Real-looking API keys, private keys, or platform tokens
  - Optional operator-supplied private blocklist (--private-blocklist <file>, one term per line)

Exit code 0 if clean, 1 if any findings are detected.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys


EXCLUDED_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", "runtime", "dist", "build"}
TEXT_SUFFIXES = {
    ".py", ".mjs", ".js", ".ts", ".json", ".md", ".txt", ".yml", ".yaml",
    ".toml", ".service", ".plist", ".sh", ".env", ".ini", ".cfg",
}

STRUCTURAL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("lan_ip_192", re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b")),
    ("lan_ip_10", re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")),
    ("lan_ip_172", re.compile(r"\b172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}\b")),
    ("abs_macos_home", re.compile(r"/Users/[A-Za-z0-9._-]+/")),
    ("abs_linux_home", re.compile(r"/home/[A-Za-z0-9._-]+/")),
    ("abs_volumes_mount", re.compile(r"/Volumes/[A-Za-z0-9._-]+/")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("openai_secret_key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("feishu_tenant_domain", re.compile(r"https?://[a-z0-9-]+\.feishu\.cn/(?:wiki|base|docx|sheets)/[A-Za-z0-9]{10,}")),
    ("real_feishu_app_id", re.compile(r"\bcli_[0-9a-f]{16}\b")),
]


def iter_candidate_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if any(part in EXCLUDED_DIRS for part in path.relative_to(root).parts):
            continue
        if not path.is_file():
            continue
        if path.suffix.lower() in TEXT_SUFFIXES or path.name in {"LICENSE", "Dockerfile", ".gitignore"}:
            files.append(path)
    return files


def scan_repository(root: Path, *, extra_terms: list[str] | None = None) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    self_path = Path(__file__).resolve()
    term_patterns = [
        (f"blocklist:{term}", re.compile(re.escape(term), re.IGNORECASE))
        for term in (extra_terms or [])
        if term.strip()
    ]

    for path in iter_candidate_files(root):
        if path.resolve() == self_path:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = str(path.relative_to(root))
        for lineno, line in enumerate(text.splitlines(), start=1):
            for rule_name, pattern in (*STRUCTURAL_PATTERNS, *term_patterns):
                if pattern.search(line):
                    findings.append({"file": rel, "line": lineno, "rule": rule_name})
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit repository for sensitive data leaks before open-sourcing.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]), help="Repository root path")
    parser.add_argument(
        "--private-blocklist",
        default="",
        help="Optional local file (outside repo) containing one sensitive term per line to check against.",
    )
    args = parser.parse_args(argv)

    extra_terms: list[str] = []
    if args.private_blocklist:
        extra_terms = [
            line.strip()
            for line in Path(args.private_blocklist).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]

    root = Path(args.root).resolve()
    findings = scan_repository(root, extra_terms=extra_terms)
    if findings:
        print(f"FAIL: Found {len(findings)} potential sensitive leak(s):")
        for item in findings:
            print(f"  - {item['file']}:{item['line']} [{item['rule']}]")
        return 1
    print(f"PASS: Desensitization audit passed with 0 findings across {len(iter_candidate_files(root))} files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

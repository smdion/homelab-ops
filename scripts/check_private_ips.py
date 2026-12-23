#!/usr/bin/env python3
"""Private IP literals only where they're defined (owner decision D2, 2026-12-23).

An address is written once: in its definition (vars/definitions/*.yaml, including network_definitions.yaml) or in
the few places vars/private_ip_allowlist.yaml lists. Every other tracked file references it. This fails on any
RFC 1918 literal (10/8, 172.16/12, 192.168/16, with or without a /prefix) outside those places. The placeholder
range 10.0.0.0/24 is allowed everywhere (docs, comments, examples). Symlinks are skipped (group_vars/all/20_* point
at the definitions, which are checked under their own path).

Exit 1 with one line per finding: path:line: literal.
"""
import argparse
import fnmatch
import ipaddress
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST = "vars/private_ip_allowlist.yaml"
PLACEHOLDER = ipaddress.ip_network("10.0.0.0/24")
PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
CANDIDATE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(/\d{1,2})?(?![\d.]*\d)")
SKIPPED_PARTS = {"future", ".git"}
SELF = {ALLOWLIST, "scripts/check_private_ips.py"}  # they name the RFC 1918 ranges themselves


def tracked_files(root):
    """Files git tracks under root; outside a git checkout (tests), every file below root."""
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files"], check=True, capture_output=True, text=True).stdout
        names = [n for n in out.splitlines() if n]
    except (subprocess.CalledProcessError, FileNotFoundError):
        names = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file() or p.is_symlink()]
    return sorted(n for n in names if not SKIPPED_PARTS.intersection(Path(n).parts))


def private_literals(text):
    """(line number, literal) for each private IP literal in text; the placeholder range is left out."""
    found = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for m in CANDIDATE.finditer(line):
            addr, prefix = m.group(1), m.group(2) or ""
            try:
                ip = ipaddress.ip_address(addr)
            except ValueError:
                continue  # 999.1.1.1, version strings and the like
            if not any(ip in net for net in PRIVATE):
                continue
            if ip in PLACEHOLDER and (not prefix or int(prefix[1:]) >= PLACEHOLDER.prefixlen):
                continue
            found.append((lineno, addr + prefix))
    return found


def load_allowlist(root):
    data = yaml.safe_load((root / ALLOWLIST).read_text()) or {}
    entries = data.get("allowed") or []
    for e in entries:
        if not e.get("path") or not e.get("reason"):
            raise SystemExit(f"{ALLOWLIST}: every entry needs a path and a reason: {e}")
    return entries


def check(root):
    entries = load_allowlist(root)
    problems = []
    for rel in tracked_files(root):
        if rel in SELF:
            continue
        path = root / rel
        if path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text()
        except (UnicodeDecodeError, OSError):
            continue  # binary files
        hits = private_literals(text)
        if not hits:
            continue
        rules = [e for e in entries if fnmatch.fnmatch(rel, e["path"])]
        for lineno, literal in hits:
            if any("only" not in e or literal in e["only"] for e in rules):
                continue
            problems.append(f"{rel}:{lineno}: {literal}")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=str(ROOT), help="repository root (default: this checkout)")
    args = ap.parse_args(argv)
    problems = check(Path(args.root))
    for p in problems:
        print(f"private IP outside its definition: {p}")
    if problems:
        print(f"{len(problems)} literal(s). Reference the definition instead (owner decision D2; {ALLOWLIST}).")
        return 1
    print("check_private_ips: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())

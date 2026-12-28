#!/usr/bin/env python3
"""Vault key hygiene, checked without the vault password (CI has none).

1. Example coverage: every vault_* name a tracked file references is listed in vars/secrets.yaml.example (active or
   commented), so a new key can't land undocumented. Fragments that only look like keys are allow-listed in
   vars/vault_allowlist.yaml (`not_keys`).
2. No dead example entries: every key the example lists is referenced by a tracked file, or is allow-listed as used
   outside the repo (`external_consumers`) or as an optional key (`optional`).
3. No key listed twice in the example.
4. Naming: example keys match vault_<area>_<name> (lower case, digits, underscores), apart from `legacy_names`.
5. Encrypted at rest: the committed vars/secrets.yaml (git HEAD, not the working file, which CI replaces with the
   example) starts with the $ANSIBLE_VAULT; header, so a decrypted vault (manage_vault -e action=decrypt, or an
   editor) can never be committed.
6. inventory.yaml is the plugin source and nothing else: a hand-written one would publish real host names.

Plan PR 3 (audit fixes; remediation #13 and the vault findings of 2026-12-09). Exit 1 with one line per problem.
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = "vars/secrets.yaml.example"
ALLOWLIST = "vars/vault_allowlist.yaml"
ENCRYPTED = ["vars/secrets.yaml"]
INVENTORY = "inventory.yaml"
INVENTORY_SOURCE = {"plugin": "homelab_definitions"}
VAULT_HEADER = b"$ANSIBLE_VAULT;"
KEY_REF = re.compile(r"\bvault_[a-z0-9_]*[a-z0-9]\b")
EXAMPLE_KEY = re.compile(r"^#?\s*(vault_[A-Za-z0-9_]+):", re.M)
NAME_OK = re.compile(r"^vault_[a-z0-9]+(_[a-z0-9]+)+$")
SCANNED = {".yaml", ".yml", ".j2", ".py", ".sh", ".cfg", ".ini", ".json", ".hbs"}
SKIPPED_PARTS = {"future", ".git", "tests"}


def tracked_files(root):
    """Files git tracks under root; outside a git checkout (tests), every file below root."""
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files"], check=True, capture_output=True, text=True).stdout
        paths = [root / p for p in out.splitlines()]
    except (subprocess.CalledProcessError, FileNotFoundError):
        paths = [p for p in root.rglob("*") if p.is_file()]
    return [p for p in paths if p.is_file()]


def committed_bytes(root, rel):
    """The committed content of rel (git HEAD), else the file on disk (no git: tests).

    CI copies the example over vars/secrets.yaml before the checks run, so the working file there is plain text on
    purpose; what must never happen is a plain-text vault in a commit.
    """
    try:
        return subprocess.run(["git", "-C", str(root), "show", f"HEAD:{rel}"], check=True, capture_output=True).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        path = root / rel
        return path.read_bytes() if path.exists() else None


def referenced_keys(root):
    """{key: first file} for every vault_* name in a scanned file (the example and the vaults themselves excluded)."""
    refs = {}
    skip = {EXAMPLE, ALLOWLIST, *ENCRYPTED}
    # Also skip what resolves to them: group_vars/all/10_secrets.yaml is a symlink to vars/secrets.yaml.
    skip_real = {(root / rel).resolve() for rel in skip}
    for path in tracked_files(root):
        rel = path.relative_to(root).as_posix()
        if rel in skip or path.resolve() in skip_real:
            continue
        if path.suffix not in SCANNED or SKIPPED_PARTS & set(path.relative_to(root).parts):
            continue
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        for key in KEY_REF.findall(text):
            refs.setdefault(key, rel)
    return refs


def check(root):
    problems = []
    allow = yaml.safe_load((root / ALLOWLIST).read_text()) or {}
    not_keys = set(allow.get("not_keys") or {})
    external = set((allow.get("external_consumers") or {}).keys())
    optional = set(allow.get("optional") or [])
    legacy = set(allow.get("legacy_names") or [])

    example_text = (root / EXAMPLE).read_text()
    listed = EXAMPLE_KEY.findall(example_text)
    seen = set()
    for key in listed:
        if key in seen:
            problems.append(f"{EXAMPLE}: {key} is listed more than once")
        seen.add(key)
        if not NAME_OK.match(key) and key not in legacy:
            problems.append(f"{EXAMPLE}: {key} does not match vault_<area>_<name> (lower case)")

    refs = referenced_keys(root)
    for key, where in sorted(refs.items()):
        if key not in seen and key not in not_keys:
            problems.append(f"{where}: {key} is not listed in {EXAMPLE} (add it, or to {ALLOWLIST} not_keys)")
    for key in sorted(seen - set(refs) - external - optional):
        problems.append(f"{EXAMPLE}: {key} is referenced by no file and not in {ALLOWLIST} "
                        "external_consumers / optional (delete it from the vault, or say who uses it)")
    for key in sorted((external | optional) - seen):
        problems.append(f"{ALLOWLIST}: {key} is allow-listed but not listed in {EXAMPLE}")

    for rel in ENCRYPTED:
        content = committed_bytes(root, rel)
        if content is not None and not content.startswith(VAULT_HEADER):
            problems.append(f"{rel}: committed without encryption (no $ANSIBLE_VAULT; header): "
                            "never commit a decrypted vault")

    content = committed_bytes(root, INVENTORY)
    try:
        source = yaml.safe_load(content) if content is not None else INVENTORY_SOURCE
    except yaml.YAMLError:
        source = None
    if source != INVENTORY_SOURCE:
        problems.append(f"{INVENTORY}: must hold only `plugin: homelab_definitions`; hosts and groups go in "
                        "vars/definitions/hosts.yaml")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=ROOT)
    args = ap.parse_args(argv)
    problems = check(args.root)
    for p in problems:
        print(p)
    if problems:
        print(f"check_vault_keys: {len(problems)} problem(s)")
        return 1
    print("check_vault_keys: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())

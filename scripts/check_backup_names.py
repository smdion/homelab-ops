#!/usr/bin/env python3
"""Backup names and paths come from filter_plugins/backup_names.py, never written by hand (owner request 2026-12-27).

In every playbook, task file, vars file and template:

  1. no path built on backup_base_dir ({{ backup_base_dir }}/... or backup_base_dir ~ ...): use
     backup_base_dir | backup_path(name), backup_files, backup_latest... Working folders are in SCRATCH.
  2. no name in the forms used before: backup_{{ x }}, backup_*, grants_{{ x }}, pg_roles_{{ x }}

Comments do not count. scripts/rename_backups.py is Python and knows the old names on purpose.

Usage: python3 scripts/check_backup_names.py     (exit 1 with file:line of each)
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRATCH = ("tmp/verify_staging_", "tmp/", "run_{{")      # working folders of a run, never a backup
PATH = re.compile(r"\{\{\s*backup_base_dir\s*\}\}/(?P<rest>[^\s\"']*)|backup_base_dir\s*(?:~|\+)")
# 'pg_roles_' ~ x is left out: discover_archives.yaml reports a missing roles file under that label
NAME = re.compile(r"(?<![\w-])(?:(?:backup|grants|pg_roles)_(?:\{\{|\*)|(?:backup|grants)_'\s*[~+])")


def problems(text):
    """[(line number, what)] of one file."""
    out = []
    for number, line in enumerate(text.split("\n"), 1):
        if line.lstrip().startswith("#"):
            continue
        line = line.split(" # ")[0]
        for m in PATH.finditer(line):
            if not (m.group("rest") or "").startswith(SCRATCH):
                out.append((number, "path built by hand: " + line.strip()[:120]))
        if NAME.search(line):
            out.append((number, "name written by hand: " + line.strip()[:120]))
    return out


def main():
    files = subprocess.run(["git", "ls-files", "*.yaml", "*.yml", "*.j2"], cwd=ROOT, capture_output=True, text=True,
                           check=True).stdout.split()
    found = ["%s:%d: %s" % (rel, number, what) for rel in files if (ROOT / rel).is_file()
             for number, what in problems((ROOT / rel).read_text())]
    print("\n".join(found + ["use the filters of filter_plugins/backup_names.py"] if found
                    else ["backup names: OK in %d files" % len(files)]))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())

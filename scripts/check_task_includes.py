#!/usr/bin/env python3
"""Every tasks/... .yaml path named in the repo must exist, and no task file may sit directly in tasks/.

ansible-playbook --syntax-check does not follow dynamic include_tasks, so a wrong path would only fail at run time.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REF = re.compile(r"(?<![\w-])(tasks/[a-z0-9_]+(?:/[a-z0-9_]+)*\.yaml)\b")


def main() -> int:
    errors = []
    loose = sorted(p.name for p in (ROOT / "tasks").glob("*.yaml"))
    if loose:
        errors.append(f"task files directly in tasks/ (put them in an area subfolder): {', '.join(loose)}")
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    for rel in files:
        path = ROOT / rel
        if rel.startswith("future/") or path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for ref in REF.findall(line):
                if not (ROOT / ref).is_file():
                    errors.append(f"{rel}:{lineno}: {ref} does not exist")
    for e in errors:
        print(f"ERROR: {e}")
    if not errors:
        print("task includes OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Every tasks/... .yaml path named in the repo must exist, no task file may sit directly in tasks/, and every
include_tasks / import_tasks names its file by the full tasks/<area>/<name>.yaml path (a bare sibling name breaks
as soon as either file moves to another area).

ansible-playbook --syntax-check does not follow dynamic include_tasks, so a wrong path would only fail at run time.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REF = re.compile(r"(?<![\w-])(tasks/[a-z0-9_]+(?:/[a-z0-9_]+)*\.yaml)\b")
# include_tasks: x.yaml  /  import_tasks: x.yaml  /  file: x.yaml on the line after a bare include_tasks:
INCLUDE = re.compile(r"^\s*-?\s*(?:ansible\.builtin\.)?(?:include|import)_tasks:\s*['\"]?([^\s'\"#]+\.ya?ml)")
INCLUDE_FILE = re.compile(r"^\s*file:\s*['\"]?([^\s'\"#]+\.ya?ml)")
BARE_INCLUDE = re.compile(r"^\s*-?\s*(?:ansible\.builtin\.)?(?:include|import)_tasks:\s*$")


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
        after_bare_include = False
        for lineno, line in enumerate(text.splitlines(), 1):
            for ref in REF.findall(line):
                if not (ROOT / ref).is_file():
                    errors.append(f"{rel}:{lineno}: {ref} does not exist")
            if rel.endswith((".yaml", ".yml")) and not rel.startswith("stacks/"):
                m = INCLUDE.match(line) or (after_bare_include and INCLUDE_FILE.match(line))
                if m and "{{" not in m.group(1) and not m.group(1).startswith("tasks/"):
                    errors.append(f"{rel}:{lineno}: include of {m.group(1)} must use its full tasks/<area>/ path")
                # file: is checked only on the first real line after a bare include_tasks:
                if line.strip() and not line.lstrip().startswith("#"):
                    after_bare_include = bool(BARE_INCLUDE.match(line))
    for e in errors:
        print(f"ERROR: {e}")
    if not errors:
        print("task includes OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

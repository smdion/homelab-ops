#!/usr/bin/env python3
"""Every tasks/... .yaml path named in the repo must exist, no task file may sit directly in tasks/, and every
include_tasks / import_tasks names its file by the full tasks/<area>/<name>.yaml path (a bare sibling name breaks
as soon as either file moves to another area).

Roles (plan PR 9 on): every roles/<role>/tasks/<name>.yaml path named in the repo must exist too, and inside a
role's tasks/ an include names a file of that role's tasks/ by its bare name, which is how Ansible resolves it there,
or a shared repo task file by its full tasks/<area>/ path (Ansible falls back to the playbook dir; plan PR 10).

ansible-playbook --syntax-check does not follow dynamic include_tasks, so a wrong path would only fail at run time.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REF = re.compile(r"(?<![\w/-])(tasks/[a-z0-9_]+(?:/[a-z0-9_]+)*\.yaml)\b")
ROLE_REF = re.compile(r"(?<![\w/-])(roles/[a-z0-9_]+/tasks/[a-z0-9_]+(?:/[a-z0-9_]+)*\.yaml)\b")
ROLE_TASKS = re.compile(r"^roles/([a-z0-9_]+)/tasks/")
# include_tasks: x.yaml  /  import_tasks: x.yaml  /  file: x.yaml on the line after a bare include_tasks:
INCLUDE = re.compile(r"^\s*-?\s*(?:ansible\.builtin\.)?(?:include|import)_tasks:\s*['\"]?([^\s'\"#]+\.ya?ml)")
INCLUDE_FILE = re.compile(r"^\s*file:\s*['\"]?([^\s'\"#]+\.ya?ml)")
BARE_INCLUDE = re.compile(r"^\s*-?\s*(?:ansible\.builtin\.)?(?:include|import)_tasks:\s*$")


def role_include_ok(root: Path, role: str, inc: str) -> bool:
    """An include inside roles/<role>/tasks/: a file of that role's tasks/ by its bare name, or a shared repo task
    file by its full tasks/<area>/ path (Ansible falls back to the playbook dir; REF checks that it exists)."""
    if "/" not in inc:
        return (root / "roles" / role / "tasks" / inc).is_file()
    return bool(REF.fullmatch(inc)) and (root / inc).is_file()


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
        role = ROLE_TASKS.match(rel)
        after_bare_include = False
        for lineno, line in enumerate(text.splitlines(), 1):
            for ref in REF.findall(line) + ROLE_REF.findall(line):
                if not (ROOT / ref).is_file():
                    errors.append(f"{rel}:{lineno}: {ref} does not exist")
            if rel.endswith((".yaml", ".yml")) and not rel.startswith("stacks/"):
                m = INCLUDE.match(line) or (after_bare_include and INCLUDE_FILE.match(line))
                if m and "{{" not in m.group(1):
                    inc = m.group(1)
                    if role:
                        if not role_include_ok(ROOT, role.group(1), inc):
                            errors.append(f"{rel}:{lineno}: include of {inc} must name a file of "
                                          f"roles/{role.group(1)}/tasks/ by its bare name, or a shared task "
                                          f"file by its full tasks/<area>/ path")
                    elif not inc.startswith("tasks/"):
                        errors.append(f"{rel}:{lineno}: include of {inc} must use its full tasks/<area>/ path")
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

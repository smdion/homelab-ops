#!/usr/bin/env python3
"""files/ and templates/ are sorted by app: nothing sits directly in them, and every files/<app>/... or
templates/<app>/... path named in the repo exists.

ansible-playbook --syntax-check does not look up the src of a copy, template or script task, so a wrong path would only
fail at run time. Not checked: docs/ (generated) and stacks/ (its headers name the role's templates).
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = ("future/", "docs/", "stacks/")
# Loose until the role that takes them exists (plan PR 11: beszel_agent, docker_host, base).
LOOSE_FOR_NOW = {
    "files/docker_netns_recover.sh",
    "templates/beszel-agent-update.service.j2",
    "templates/beszel-agent-update.timer.j2",
    "templates/beszel-agent.service.j2",
    "templates/docker-netns-recover.service.j2",
    "templates/netplan-loopback-aliases.j2",
}
# A path with a known file type, optionally inside a role: at the start of a word, or after a quote or }} and a slash
# (added to playbook_dir). Anything longer is another place: a path on a host, a URL.
REF = re.compile(r"(?:(?<![\w/}.-])|(?<=['\"}]/))((?:roles/[a-z0-9_]+/)?(?:files|templates)/[\w./-]*\w\.(?:py|sh|j2|crt|txt|conf|yaml|yml|json|png|svg))\b")


def loose_files(tracked) -> list:
    """Tracked files directly in files/ or templates/, except the ones a role will take."""
    return sorted(f for f in tracked if re.fullmatch(r"(?:files|templates)/[^/]+", f) and f not in LOOSE_FOR_NOW)


def missing_refs(rel: str, line: str, tracked) -> list:
    """The paths named in a line of file `rel` that are not in the repo. Inside a role, its own files/ and templates/
    count as well."""
    role = re.match(r"roles/[a-z0-9_]+/", rel)
    return [ref for ref in REF.findall(line)
            if ref not in tracked and not (role and role.group(0) + ref in tracked)]


def main() -> int:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    tracked = set(out.splitlines())
    errors = [f"{f}: put it in a folder named after its app" for f in loose_files(tracked)]
    errors += [f"LOOSE_FOR_NOW names {f}, which is gone: remove the entry" for f in sorted(LOOSE_FOR_NOW - tracked)]
    for rel in sorted(tracked):
        path = ROOT / rel
        if rel.startswith(SKIP) or path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            errors += [f"{rel}:{lineno}: {ref} does not exist" for ref in missing_refs(rel, line, tracked)]
    for e in errors:
        print(f"ERROR: {e}")
    if not errors:
        print("file layout OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

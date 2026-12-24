#!/usr/bin/env python3
"""Every ${VAR} a generated stack's compose uses must be defined in that stack's generated .env.

roles/docker_stacks/templates/env.j2 writes a stack's .env from: the stack's globals (MEM_LIMIT, TZ, ...), each member
container's <PREFIX>_IMAGE / <PREFIX>_TAG, every member's `env:` keys, and the stack's `env_extra` lines. compose.j2
and the stack's docker-compose.override.j2 / docker-compose.test.j2 then reference them as ${VAR}. A ${VAR} that no
source defines is silently blank at run time: compose only warns ("The "EMAIL" variable is not set. Defaulting to a
blank string."), which is how SWAG ran with an empty Let's Encrypt EMAIL until 2026-12-11.

Not flagged: $${VAR} (compose's escape for a literal $, expanded by the container's shell) and ${VAR:-default},
${VAR-default}, ${VAR:?msg}, ${VAR:+alt} (they say what happens when VAR is unset).
"""
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFS = ROOT / "vars" / "definitions"
# roles/docker_stacks/templates/env.j2 _global_map: stack globals name -> the .env variable it writes.
GLOBALS = {"mem_limit": "MEM_LIMIT", "restart": "RESTART", "tz": "TZ", "puid": "PUID", "pgid": "PGID",
           "umask": "UMASK", "appsdir": "APPSDIR"}
DEFAULT_GLOBALS = list(GLOBALS)
# A ${NAME} not preceded by another $, with or without an operator; group 2 is the operator part, if any.
REF = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)((?::?[-?+])[^}]*)?\}")
ENV_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=")


def strings(obj):
    """Every string (keys and values) inside a nested dict / list."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for key, value in obj.items():
            yield from strings(key)
            yield from strings(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from strings(value)


def defined_vars(stack, stack_def, members):
    out = {GLOBALS[g] for g in stack_def.get("globals", DEFAULT_GLOBALS)}
    for name, cdef in members.items():
        prefix = (cdef.get("compose") or {}).get("image_var", name.upper().replace("-", "_"))
        out |= {prefix + "_IMAGE", prefix + "_TAG"}
        out |= set((cdef.get("env") or {}).keys())
    for line in str(stack_def.get("env_extra", "")).splitlines():
        match = ENV_LINE.match(line)
        if match:
            out.add(match.group(1))
    return out


def unfed(text, defined):
    return sorted({name for name, op in REF.findall(text) if not op and name not in defined})


def main() -> int:
    containers = yaml.safe_load((DEFS / "container_definitions.yaml").read_text())["container_definitions"]
    stacks = yaml.safe_load((DEFS / "stack_definitions.yaml").read_text())["stack_definitions"]
    errors = []
    for stack, stack_def in stacks.items():
        if not (stack_def.get("generate_env") and stack_def.get("generate_compose")):
            continue
        members = {n: d for n, d in containers.items() if (d or {}).get("stack") == stack}
        defined = defined_vars(stack, stack_def, members)
        for name, cdef in members.items():
            for var in unfed("\n".join(strings(cdef.get("compose") or {})), defined):
                errors.append(f"stack {stack}: container {name} uses ${{{var}}}, which its .env never defines")
        for extra in ("docker-compose.override.j2", "docker-compose.test.j2"):
            path = ROOT / "stacks" / stack / extra
            if path.is_file():
                for var in unfed(path.read_text(), defined):
                    errors.append(f"stack {stack}: stacks/{stack}/{extra} uses ${{{var}}}, which its .env never defines")
    for error in errors:
        print(f"ERROR: {error}")
    if errors:
        print("Define the variable in that container's `env:` (it lands in the stack .env), or use ${VAR:-default}.")
        return 1
    print(f"OK: every ${{VAR}} in {len(stacks)} generated stacks is defined in its .env")
    return 0


if __name__ == "__main__":
    sys.exit(main())

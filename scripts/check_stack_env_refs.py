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

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "filter_plugins")]
import definitions  # noqa: E402
import stack_env  # noqa: E402

# A ${NAME} not preceded by another $, with or without an operator; group 2 is the operator part, if any.
REF = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)((?::?[-?+])[^}]*)?\}")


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


def defined_vars(stack_def, members):
    out = stack_env.global_vars(stack_def) | {key for key, _ in stack_env.extra_lines(stack_def)}
    for name, cdef in members.items():
        prefix = stack_env.image_prefix(name, cdef)
        out |= {prefix + "_IMAGE", prefix + "_TAG"}
        out |= set((cdef.get("env") or {}).keys())
    return out


def unfed(text, defined):
    return sorted({name for name, op in REF.findall(text) if not op and name not in defined})


def main() -> int:
    defs = definitions.load()
    containers, stacks = defs["container_definitions"], defs["stack_definitions"]
    errors = []
    for stack, stack_def in stacks.items():
        members = {n: d for n, d in containers.items() if (d or {}).get("stack") == stack}
        defined = defined_vars(stack_def, members)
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

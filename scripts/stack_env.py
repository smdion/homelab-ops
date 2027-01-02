"""What roles/docker_stacks/templates/env.j2 writes into a stack's .env, for the checks that need to know.

Used by check_stack_env_refs.py, check_catalog_conflicts.py and check_container_catalog.py.
tests/unit/test_check_stack_env_refs.py renders the real template and compares.
"""
import re

# name in the stack's `globals:` -> the variable
GLOBALS = {"mem_limit": "MEM_LIMIT", "restart": "RESTART", "tz": "TZ", "puid": "PUID", "pgid": "PGID",
           "umask": "UMASK", "appsdir": "APPSDIR"}
ENV_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def global_vars(stack_def):
    """The variables of the shared settings this stack takes (default: all)."""
    return {GLOBALS[name] for name in stack_def.get("globals", GLOBALS)}


def image_prefix(key, container):
    """<PREFIX> in <PREFIX>_IMAGE and <PREFIX>_TAG."""
    return (container.get("compose") or {}).get("image_var") or key.upper().replace("-", "_")


def extra_lines(stack_def):
    """(KEY, value) of the env_extra lines; Jinja tags, comments and blank lines do not match."""
    for line in str(stack_def.get("env_extra") or "").splitlines():
        match = ENV_LINE.match(line)
        if match:
            yield match.group(1), match.group(2)

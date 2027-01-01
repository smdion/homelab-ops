#!/usr/bin/env python3
"""Catalog collisions that the renderers resolve silently fail CI instead (plan B6, remediation #27).

1. One .env key with two different values in one stack. roles/docker_stacks/templates/env.j2 writes each key once, first wins
   (the definition order of container_definitions), so a second container that sets the same key to a
   different value never gets its value, and nothing says so. Keys counted: each member's `env:` keys, its
   <PREFIX>_IMAGE / <PREFIX>_TAG (two members may share an `image_var`, but only with the same image and tag),
   and the `env_extra` lines. A key written twice with identical text is fine (env.j2 keeps the first copy,
   and they agree). Values are compared as written, before Jinja: two spellings that would render alike still
   fail, so write them identically.
   A member `env:` key or an `env_extra` line that redefines one of the stack's globals (TZ, PUID, ...) is
   flagged too: the .env would carry the key twice, and which copy compose takes is not something to rely on.

2. One proxy name used by two catalog entries. deploy_app_config.yaml (app=swag) writes each entry to
   <subdomain>.conf, so a second entry with the same subdomain overwrites the first file (cleanuparr did this
   with its labels and its proxy: block until homelab.proxy.complex was set, #21); an alias equal to another
   entry's subdomain or alias is a duplicate nginx server_name. The entries come from
   filter_plugins/service_catalog.py, the same function SWAG and Homepage use.

3. Two containers that only work together on the same version (`same_version_as`, filter_plugins/same_version.py) and
   are pinned to different ones.
"""
import importlib.util
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFS = ROOT / "vars" / "definitions" / "generated"
# roles/docker_stacks/templates/env.j2 _global_map (scripts/check_stack_env_refs.py keeps the same copy, pinned by its test).
GLOBALS = {"mem_limit": "MEM_LIMIT", "restart": "RESTART", "tz": "TZ", "puid": "PUID", "pgid": "PGID",
           "umask": "UMASK", "appsdir": "APPSDIR"}
DEFAULT_GLOBALS = list(GLOBALS)
ENV_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def _load(name, key):
    return (yaml.safe_load((DEFS / name).read_text()) or {}).get(key) or {}


def _filter_module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "filter_plugins" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _env_extra(text):
    """KEY=value pairs of an env_extra block (comments and blank lines skipped)."""
    for line in str(text or "").splitlines():
        match = ENV_LINE.match(line)   # Jinja tags, comments and blank lines do not match
        if match:
            yield match.group(1), match.group(2)


def _member_keys(members):
    """(key, value, where) for every key env.j2 writes from the members, in its order: images/tags, then env."""
    for name, cdef in members:
        if "image" not in cdef:   # borrows another member's image_var (authentik_worker)
            continue
        prefix = (cdef.get("compose") or {}).get("image_var", name.upper().replace("-", "_"))
        yield prefix + "_IMAGE", str(cdef.get("image")), f"container {name}"
        yield prefix + "_TAG", str(cdef.get("tag")), f"container {name}"
    for name, cdef in members:
        for key, value in (cdef.get("env") or {}).items():
            yield str(key), str(value), f"container {name}"


def _stack_conflicts(stack, stack_def, members):
    errors = []
    globals_ = {GLOBALS[g] for g in stack_def.get("globals", DEFAULT_GLOBALS) if g in GLOBALS}
    seen = {}   # key -> (value, where)
    for key, value, where in _member_keys(members):
        if key in globals_:
            errors.append(f"stack {stack}: {where} sets {key}, which the stack globals already write")
        elif key in seen and seen[key][0] != value:
            errors.append(f"stack {stack}: {key} is set by {seen[key][1]} and, differently, by {where} "
                          f"(env.j2 keeps only the first)")
        else:
            seen.setdefault(key, (value, where))
    # env_extra is raw Jinja: its if/else branches may set one key several ways on purpose (infra's Dozzle
    # block), so it is checked against the member keys and the globals only, never against itself.
    for key in dict.fromkeys(k for k, _ in _env_extra(stack_def.get("env_extra"))):
        if key in globals_:
            errors.append(f"stack {stack}: env_extra sets {key}, which the stack globals already write")
        elif key in seen:
            errors.append(f"stack {stack}: env_extra sets {key}, which {seen[key][1]} already sets")
    return errors


def env_conflicts(containers, stacks):
    errors = []
    for stack, stack_def in stacks.items():
        members = [(n, d or {}) for n, d in containers.items() if (d or {}).get("stack") == stack]
        errors += _stack_conflicts(stack, stack_def or {}, members)
    return errors


def proxy_conflicts(catalog):
    errors = []
    owner = {}   # name -> description of the entry that claimed it
    for entry in catalog:
        swag = entry["swag"]
        names = [("subdomain", str(swag.get("subdomain", "")))]
        names += [("alias", str(a)) for a in swag.get("aliases") or []]
        here = f"{entry['kind']} {entry['key']}"
        for what, name in names:
            if not name:
                continue
            if name in owner and owner[name] != here:
                errors.append(f"proxy name {name!r} ({what} of {here}) is already used by {owner[name]}")
                continue
            owner.setdefault(name, here)
    return errors


def main() -> int:
    containers = _load("container_definitions.yaml", "container_definitions")
    stacks = _load("stack_definitions.yaml", "stack_definitions")
    hosts = _load("host_definitions.yaml", "host_definitions")
    vms = _load("vm_definitions.yaml", "vm_definitions")
    catalog = _filter_module("service_catalog").service_catalog(containers, vms, hosts, "")
    versions = _filter_module("same_version").same_version_problems(containers)
    for error in versions:
        print(f"ERROR: {error}")
    errors = env_conflicts(containers, stacks) + proxy_conflicts(catalog)
    for error in errors:
        print(f"ERROR: {error}")
    if errors:
        print("Give each .env key one value per stack and each proxy subdomain/alias one owner "
              "(a container with a proxy: block sets homelab.proxy.complex: \"true\" on its labels).")
    if errors or versions:
        return 1
    print(f"OK: no .env key conflicts in {len(stacks)} stacks, no duplicate names in {len(catalog)} proxy entries")
    return 0


if __name__ == "__main__":
    sys.exit(main())

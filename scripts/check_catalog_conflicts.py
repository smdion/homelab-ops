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

4. A proxied service without a dashboard tile (`dashboard: {group: ...}`, or `{hide: true}`), or a tile in a group that
   homepage_layout (vars/configs/apps/homepage.yaml) does not have. The daily Homepage job stops on either.
"""
import importlib.util
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import stack_env  # noqa: E402


def _filter_module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "filter_plugins" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _member_keys(members):
    """(key, value, where) for every key env.j2 writes from the members, in its order: images/tags, then env."""
    for name, cdef in members:
        if "image" not in cdef:   # borrows another member's image_var (authentik_worker)
            continue
        prefix = stack_env.image_prefix(name, cdef)
        yield prefix + "_IMAGE", str(cdef.get("image")), f"container {name}"
        yield prefix + "_TAG", str(cdef.get("tag")), f"container {name}"
    for name, cdef in members:
        for key, value in (cdef.get("env") or {}).items():
            yield str(key), str(value), f"container {name}"


def _stack_conflicts(stack, stack_def, members):
    errors = []
    globals_ = stack_env.global_vars(stack_def)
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
    for key in dict.fromkeys(k for k, _ in stack_env.extra_lines(stack_def)):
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


def dashboard_errors(containers, vms, hosts, layout):
    catalog = _filter_module("service_catalog")
    return ([f"{entry}: no dashboard: {{group: ...}} or {{hide: true}}"
             for entry in catalog.dashboard_uncovered(containers, vms, hosts)]
            + ["dashboard tile " + problem
               for problem in catalog.dashboard_problems(catalog.dashboard_tiles(containers, vms, hosts), layout)])


def main() -> int:
    defs = _filter_module("definitions").load()
    containers, stacks = defs["container_definitions"], defs["stack_definitions"]
    catalog = _filter_module("service_catalog").service_catalog(containers, defs["vm_definitions"],
                                                                defs["host_definitions"], "")
    layout = yaml.safe_load((ROOT / "vars/configs/apps/homepage.yaml").read_text())["homepage_layout"]
    others = (_filter_module("same_version").same_version_problems(containers)
              + dashboard_errors(containers, defs["vm_definitions"], defs["host_definitions"], layout))
    for error in others:
        print(f"ERROR: {error}")
    errors = env_conflicts(containers, stacks) + proxy_conflicts(catalog)
    for error in errors:
        print(f"ERROR: {error}")
    if errors:
        print("Give each .env key one value per stack and each proxy subdomain/alias one owner "
              "(a container with a proxy: block sets homelab.proxy.complex: \"true\" on its labels).")
    if errors or others:
        return 1
    print(f"OK: no .env key conflicts in {len(stacks)} stacks, no duplicate names in {len(catalog)} proxy entries")
    return 0


if __name__ == "__main__":
    sys.exit(main())

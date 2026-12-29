#!/usr/bin/env python3
"""Fail if a playbook has no entry in the Semaphore template registry, or the registry is inconsistent.

Semaphore templates are IaC: vars/configs/semaphore_templates.yaml is the single source (see the header of that file and
deploy_semaphore_templates.yaml). Every playbook with a `# Category:` header must appear in it as some template's
`playbook:`, unless it is listed in EXEMPT with a reason. Also checks the registry itself: unique names, `Verb — Target`
naming, schedule entries (a paused one, `active: false`, must carry a `paused_reason`), and the project objects (plan
PR 21: keys, repositories, views, inventories, environments): unique names, no field that could hold secret material,
and every reference resolves, including each template's view, inventory and environment.

Usage: python3 scripts/check_semaphore_templates.py     (exit 1 with a list when something is wrong)
"""
import glob
import os
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXEMPT = {}

# Project objects (plan PR 21): registry key -> (naming field, allowed fields). The allowed lists are closed on
# purpose: keys and environment secrets hold NAMES only, so a field that could carry key material or a secret value
# (secret, private_key, password, value, ...) is refused rather than silently committed.
OBJECT_SECTIONS = {
    "semaphore_keys": ("name", {"name", "type"}),
    "semaphore_repositories": ("name", {"name", "git_url", "git_branch", "ssh_key"}),
    "semaphore_views": ("title", {"title", "position"}),
    "semaphore_inventories": ("name", {"name", "type", "inventory", "ssh_key", "become_key", "repository"}),
    "semaphore_environments": ("name", {"name", "json", "env", "secrets"}),
}
KEY_TYPES = {"ssh", "login_password", "none", "string"}
ENV_SECRET_FIELDS = {"name", "type"}
ENV_SECRET_TYPES = {"var", "env"}


def object_problems(reg):
    """The registry's project objects: every section present, names unique, fields closed (no secret material), every
    reference resolves (inventory/repository keys, inventory repository, the vault key, and each template's view,
    inventory and environment). Returns a list of problem strings."""
    problems = []
    names = {}
    for section, (field, allowed) in OBJECT_SECTIONS.items():
        entries = reg.get(section)
        if not isinstance(entries, list) or not entries:
            problems.append(f"{section}: missing or empty (the sync compares it with live)")
            names[section] = set()
            continue
        seen = set()
        for e in entries:
            n = e.get(field) if isinstance(e, dict) else None
            if not n:
                problems.append(f"{section}: an entry has no {field}")
                continue
            if n in seen:
                problems.append(f"{section}: duplicate {field} {n!r}")
            seen.add(n)
            unknown = set(e) - allowed
            if unknown:
                problems.append(f"{section} {n}: field(s) not allowed {', '.join(sorted(unknown))} "
                                f"(allowed: {', '.join(sorted(allowed))}; never secret material)")
        names[section] = seen
    keys, repos = names["semaphore_keys"], names["semaphore_repositories"]
    for k in reg.get("semaphore_keys") or []:
        if isinstance(k, dict) and k.get("type") not in KEY_TYPES:
            problems.append(f"semaphore_keys {k.get('name')}: type {k.get('type')!r} not one of {sorted(KEY_TYPES)}")
    for r in reg.get("semaphore_repositories") or []:
        if isinstance(r, dict) and r.get("ssh_key") not in keys:
            problems.append(f"semaphore_repositories {r.get('name')}: unknown ssh_key {r.get('ssh_key')!r}")
    for v in reg.get("semaphore_views") or []:
        if isinstance(v, dict) and not isinstance(v.get("position"), int):
            problems.append(f"semaphore_views {v.get('title')}: position must be an integer")
    for i in reg.get("semaphore_inventories") or []:
        if not isinstance(i, dict):
            continue
        for f in ("type", "inventory"):
            if not i.get(f):
                problems.append(f"semaphore_inventories {i.get('name')}: no {f}")
        for f in ("ssh_key", "become_key"):
            if i.get(f) is not None and i[f] not in keys:
                problems.append(f"semaphore_inventories {i.get('name')}: unknown {f} {i[f]!r}")
        if i.get("repository") is not None and i["repository"] not in repos:
            problems.append(f"semaphore_inventories {i.get('name')}: unknown repository {i['repository']!r}")
    for e in reg.get("semaphore_environments") or []:
        if not isinstance(e, dict):
            continue
        for f in ("json", "env"):
            if f in e and not isinstance(e[f], dict):
                problems.append(f"semaphore_environments {e.get('name')}: {f} must be a mapping")
        if "json" not in e:
            problems.append(f"semaphore_environments {e.get('name')}: no json (use {{}} for none)")
        for s in e.get("secrets") or []:
            if not isinstance(s, dict) or set(s) != ENV_SECRET_FIELDS or s.get("type") not in ENV_SECRET_TYPES:
                problems.append(f"semaphore_environments {e.get('name')}: a secret must be exactly "
                                f"{{name, type: var|env}} (names only, never the value)")
    vault_key = (reg.get("semaphore_template_defaults") or {}).get("vault_key", "ansible-vault")
    if vault_key not in keys:
        problems.append(f"semaphore_template_defaults.vault_key {vault_key!r} is not in semaphore_keys")
    for t in reg.get("semaphore_templates") or []:
        for f, section in (("view", "semaphore_views"), ("inventory", "semaphore_inventories"),
                           ("environment", "semaphore_environments")):
            if t.get(f) not in names[section]:
                problems.append(f"{t.get('name')}: unknown {f} {t.get(f)!r} (not in {section})")
    return problems


def unscheduled_not_exempt(templates):
    """Offline twin of maintain_health CHECK 28 (tasks/health/28_schedule_coverage.yaml): a template with no
    `schedule:` must be exempt in its playbook, by the whole-playbook marker (`# Schedule: none`) or by a
    `# Schedule-exempt: <text>` line whose text appears in the template name. Otherwise the health run alerts."""
    import re

    with open(os.path.join(ROOT, "group_vars", "all", "40_health.yaml")) as f:
        cfg = yaml.safe_load(f)
    marker, pattern = cfg["schedule_exempt_marker"], cfg["schedule_exempt_pattern"]
    problems = []
    for t in templates:
        if t.get("schedule"):
            continue
        path = os.path.join(ROOT, t["playbook"])
        if not os.path.exists(path):
            continue  # reported above
        with open(path) as f:
            content = f.read()
        exempt = [p.strip() for p in re.findall(re.escape(pattern) + r"\s*(.+)", content)]
        if marker not in content and not any(p in t["name"] for p in exempt):
            problems.append(f"{t['name']}: no schedule and {t['playbook']} does not exempt it "
                            f"(add '{marker}' or '{pattern} <part of the template name>'; health CHECK 28 alerts)")
    return problems


def production_dr_scheduled(templates):
    """A dr_rebuild.yaml template that does not pin vm_name=test-vm is a PRODUCTION DR entry point ("DR — Rebuild
    [Core|Apps|Dev]", which reuses and restores over the production VM). It must never
    carry a schedule, paused or not (plan §6 / B-DR). Rehearsals pin vm_name=test-vm (a test-pool slot)."""
    problems = []
    for t in templates:
        if t["playbook"] != "dr_rebuild.yaml":
            continue
        if "vm_name=test-vm" in (t.get("arguments") or ""):
            continue
        if t.get("schedule"):
            problems.append(f"{t['name']}: a production DR rebuild (restores over the production VM) must never "
                            "have a schedule; rehearse with a vm_name=test-vm template instead")
    return problems


CONFIRM_TARGET_PLAYBOOKS = {"restore_hosts.yaml", "restore_databases.yaml", "restore_app.yaml", "restore_amp.yaml",
                            "rollback_docker.yaml", "dr_rebuild.yaml"}


def prefilled_confirm(reg):
    """The playbooks that overwrite live data ask the operator to repeat the target's name in confirm
    (tasks/restore/confirm_target.yaml). A template that pre-fills it, in its arguments or its environment, turns the
    question off (roadmap G11). Only the DR rehearsal may: it is pinned to a test slot (vm_name=test-vm)."""
    problems = []
    envs = {e.get("name"): e for e in reg.get("semaphore_environments") or [] if isinstance(e, dict)}
    for t in reg.get("semaphore_templates") or []:
        if t.get("playbook") not in CONFIRM_TARGET_PLAYBOOKS:
            continue
        arguments = t.get("arguments") or ""
        if t["playbook"] == "dr_rebuild.yaml" and "vm_name=test-vm" in arguments:
            continue
        if "confirm" in arguments or "confirm" in (envs.get(t.get("environment")) or {}).get("json", {}):
            problems.append(f"{t['name']}: confirm must not be pre-filled; whoever starts it types the target's name")
    return problems


SCHEDULE_KEYS = {"cron", "name", "active", "paused_reason"}


def schedule_problems(templates):
    """Each schedule is {cron, name[, active, paused_reason]}. `active` may only be `false` (true is the default), and a
    paused schedule must say why in `paused_reason`, so a pause is always deliberate and explained in git."""
    problems = []
    for t in templates:
        for s in t.get("schedule") or []:
            where = f"{t['name']} @ {s.get('cron')}"
            unknown = set(s) - SCHEDULE_KEYS
            if unknown:
                problems.append(f"{where}: unknown schedule key(s) {', '.join(sorted(unknown))}")
            if not s.get("cron"):
                problems.append(f"{t['name']}: a schedule has no cron")
            if "active" in s and s["active"] is not False:
                problems.append(f"{where}: active may only be false (omit it for an active schedule)")
            if s.get("active") is False and not str(s.get("paused_reason") or "").strip():
                problems.append(f"{where}: a paused schedule (active: false) needs a paused_reason")
            if "paused_reason" in s and s.get("active") is not False:
                problems.append(f"{where}: paused_reason without active: false")
    return problems


def main():
    with open(os.path.join(ROOT, "vars", "configs", "semaphore_templates.yaml")) as f:
        reg = yaml.safe_load(f)
    templates = reg["semaphore_templates"]
    problems, names = [], set()
    for t in templates:
        n = t["name"]
        if n in names:
            problems.append(f"duplicate template name: {n}")
        names.add(n)
        if " — " not in n:
            problems.append(f"{n}: name should be 'Verb — Target [Subtype]' (em-dash)")
        if not os.path.exists(os.path.join(ROOT, t["playbook"])):
            problems.append(f"{n}: playbook {t['playbook']} does not exist")
    covered = {t["playbook"] for t in templates}
    for path in sorted(glob.glob(os.path.join(ROOT, "*.yaml"))):
        pb = os.path.basename(path)
        with open(path) as f:
            head = f.read(600)
        if "# Category:" in head and pb not in covered and pb not in EXEMPT:
            problems.append(f"{pb}: no template in the registry (add one, or exempt it with a reason in this script)")
    problems += unscheduled_not_exempt(templates)
    problems += schedule_problems(templates)
    problems += production_dr_scheduled(templates)
    problems += prefilled_confirm(reg)
    problems += object_problems(reg)
    if problems:
        print("Semaphore template registry problems:")
        for p in problems:
            print(f"  - {p}")
        return 1
    objects = ", ".join(f"{len(reg[s])} {s.removeprefix('semaphore_')}" for s in OBJECT_SECTIONS)
    print(f"ok: {len(templates)} template(s), every playbook covered ({len(EXEMPT)} exempt); {objects}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

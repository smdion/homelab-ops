#!/usr/bin/env python3
"""Fail if a playbook has no entry in the Semaphore template registry, or the registry is inconsistent.

Semaphore templates are IaC: vars/configs/semaphore_templates.yaml is the single source (see the header of that file and
deploy_semaphore_templates.yaml). Every playbook with a `# Category:` header must appear in it as some template's
`playbook:`, unless it is listed in EXEMPT with a reason. Also checks the registry itself: unique names, known views,
`Verb — Target` naming, and schedule entries (a paused one, `active: false`, must carry a `paused_reason`).

Usage: python3 scripts/check_semaphore_templates.py     (exit 1 with a list when something is wrong)
"""
import glob
import os
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VIEWS = {"Backups", "Updates", "Maintenance", "Downloads", "Verify", "Restore", "Deploy", "Setup"}
EXEMPT = {}


def unscheduled_not_exempt(templates):
    """Offline twin of maintain_health CHECK 28 (tasks/health/28_schedule_coverage.yaml): a template with no
    `schedule:` must be exempt in its playbook, by the whole-playbook marker (`# Schedule: none`) or by a
    `# Schedule-exempt: <text>` line whose text appears in the template name. Otherwise the health run alerts."""
    import re

    with open(os.path.join(ROOT, "vars", "configs", "health.yaml")) as f:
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
    [Core|Apps|Dev]": vm_name defaults to the role, so it reuses and restores over the production VM). It must never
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
        if t["view"] not in VIEWS:
            problems.append(f"{n}: unknown view {t['view']!r} (allowed: {', '.join(sorted(VIEWS))})")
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
    if problems:
        print("Semaphore template registry problems:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"ok: {len(templates)} template(s), every playbook covered ({len(EXEMPT)} exempt)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

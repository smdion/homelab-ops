#!/usr/bin/env python3
"""Fail if a build/deploy/retire/restore playbook is missing the monitoring hook (Beszel + Dozzle).

Every playbook that creates, changes, retires or restores a host must import the shared "Sync monitoring" play
(_sync_monitoring.yaml, which runs tasks/monitoring/monitoring_hook.yaml), so monitoring is registered and cleaned up as
part of the same run. See homelab-docs infrastructure/monitoring.md. A new build_*/deploy_* playbook is covered
automatically by the glob below; anything else that touches hosts goes in EXTRA. One that only pushes settings goes in
CONFIG_ONLY and must not import the play. Any other opt-out needs a reason in EXEMPT.

Usage: python3 scripts/check_monitoring_hooks.py     (exit 1 and a list when something is missing)
"""
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = "tasks/monitoring/monitoring_hook.yaml"
PLAY = "_sync_monitoring.yaml"
# tasks/vm/post_build.yaml runs the hook as its first step, so a playbook ending with it is hooked too.
POST_BUILD = "tasks/vm/post_build.yaml"
GLOBS = ["build_*.yaml", "deploy_*.yaml"]
EXTRA = ["bootstrap_amp", "apply_role", "dr_rebuild", "reip_vmid", "retire_vm", "cleanup_test_vms",
         "restore_hosts", "restore_app", "restore_databases", "restore_amp"]
EXEMPT = {
    "deploy_beszel_monitoring": "it IS the Beszel sync (tasks/monitoring/beszel_sync.yaml); hooking it would run the sync twice",
    "deploy_dozzle_hub": "it IS the Dozzle sync (tasks/monitoring/dozzle_sync.yaml); hooking it would run the sync twice",
}
# These push settings to something that already runs. They cannot add or remove a host or a container host, so the sync
# had nothing to do there (owner decision 2026-12-29). The weekly maintain_monitoring.yaml and health CHECK 32 / 33 stay.
CONFIG_ONLY = ["deploy_crowdsec_configs", "deploy_docs", "deploy_edge_proxy", "deploy_grafana", "deploy_homepage_config",
               "deploy_mariadb_config", "deploy_pikvm_config", "deploy_semaphore_templates", "deploy_swag_configs",
               "deploy_unraid_user_scripts"]


def _uses(text, path):
    """True when a task or play includes or imports `path` (a comment that names it does not count)."""
    return re.search(r"^[^#\n]*\b(?:include_tasks|import_tasks|import_playbook|file):\s*[\"']?%s\b" % re.escape(path),
                     text, re.M) is not None


def _read(root, name):
    path = os.path.join(root, name)
    if not os.path.exists(path):
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()


def problems(root=ROOT):
    """(['<what is wrong>', ...], number of playbooks checked)"""
    out = [f"{path} does not include {HOOK}" for path in (PLAY, POST_BUILD) if not _uses(_read(root, path), HOOK)]
    names = {os.path.basename(p)[:-5] for g in GLOBS for p in glob.glob(os.path.join(root, g))}
    names |= {n for n in EXTRA if os.path.exists(os.path.join(root, f"{n}.yaml"))}
    names -= set(EXEMPT) | set(CONFIG_ONLY)
    out += [f"{name}.yaml is in CONFIG_ONLY but imports {PLAY}" for name in CONFIG_ONLY
            if _uses(_read(root, f"{name}.yaml"), PLAY)]
    for name in sorted(names):
        text = _read(root, f"{name}.yaml")
        if _uses(text, PLAY):
            given = re.search(r"^[^#\n]*\bplaybook_name:\s*[\"']?([\w.-]+)", text, re.M)
            if given and given.group(1) != f"{name}.yaml":
                out.append(f"{name}.yaml passes playbook_name {given.group(1)}")
        elif not _uses(text, POST_BUILD):
            out.append(f"{name}.yaml does not import {PLAY} (see the comment at the top of that file)")
    return out, len(names)


def main():
    found, count = problems()
    if found:
        print("monitoring hook problems:")
        for line in found:
            print(f"  {line}")
        return 1
    print(f"ok: {count} playbook(s) hooked, {len(CONFIG_ONLY)} settings only, {len(EXEMPT)} exempt")
    return 0


if __name__ == "__main__":
    sys.exit(main())

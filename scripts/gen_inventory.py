#!/usr/bin/env python3
"""Render the Ansible inventory from the host model (vars/definitions/hosts.yaml), or compare it with an inventory.

Plan Phase 1 PR 7 (homelab-docs tasks/repo-structure-proposal.md §3.2). Runs load the inventory through the plugin
(inventory.yaml, inventory_plugins/homelab_definitions.py), which shares filter_plugins/inventory_model.py with this
script; use this one to see it as INI or to compare it with another. The output holds real FQDNs, so it is never
committed (the repo is public).

    python3 scripts/gen_inventory.py --domain-local D --domain-ext E            # INI on stdout
    python3 scripts/gen_inventory.py ... --format json                          # {hosts, groups, children}
    python3 scripts/gen_inventory.py ... --compare /path/to/decrypted-inventory  # diff summary only, exit 1 on drift

Domains default to the environment variables HOMELAB_DOMAIN_LOCAL / HOMELAB_DOMAIN_EXT. --compare reads the other
inventory with `ansible-inventory --list` and prints names and counts only, never variable values. The weekly
equivalent is CHECK 40 (tasks/health/40_inventory_equality.yaml), which compares with the live inventory in memory.
"""
import argparse
import json
import os
import subprocess
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'filter_plugins'))
import inventory_model as im  # noqa: E402

SOURCE = 'vars/definitions/hosts.yaml'


def load_model(root=ROOT):
    with open(os.path.join(root, SOURCE)) as f:
        return (yaml.safe_load(f) or {})['host_model']


def live_inventory(path):
    """(groups with children expanded, {host: hostvars}) from `ansible-inventory --list`."""
    # Run outside the repo: from here ansible-inventory would also load the repo's group_vars (and need the vault).
    path = os.path.abspath(path)
    out = subprocess.run(['ansible-inventory', '-i', path, '--list'], check=True, capture_output=True, text=True,
                         cwd=os.path.dirname(path)).stdout
    data = json.loads(out)
    hostvars = (data.get('_meta') or {}).get('hostvars') or {}

    def members(g, seen=()):
        node = data.get(g) or {}
        s = set(node.get('hosts') or [])
        for k in node.get('children') or []:
            if k not in seen:
                s |= members(k, seen + (g,))
        return s

    return {g: sorted(members(g)) for g in data if g != '_meta'}, hostvars


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--domain-local', default=os.environ.get('HOMELAB_DOMAIN_LOCAL'))
    ap.add_argument('--domain-ext', default=os.environ.get('HOMELAB_DOMAIN_EXT'))
    ap.add_argument('--format', choices=['ini', 'json'], default='ini')
    ap.add_argument('--compare', metavar='INVENTORY', help='compare with this inventory; print a diff summary only')
    a = ap.parse_args(argv)
    if not a.domain_local or not a.domain_ext:
        ap.error('both domains are needed (--domain-local/--domain-ext or HOMELAB_DOMAIN_LOCAL/HOMELAB_DOMAIN_EXT)')
    inv = im.build_inventory(load_model(), a.domain_local, a.domain_ext)
    if a.compare:
        groups, hostvars = live_inventory(a.compare)
        findings = im.inventory_drift(inv, groups, hostvars)
        s = im.inventory_summary(inv)
        print('generated: %d groups (+%d role_* groups), %d hosts, %d with ansible_host'
              % (s['groups'], s['role_groups'], s['hosts'], s['ansible_host']))
        print('compared:  %d groups, %d hosts' % (len([g for g in groups if g not in ('all', 'ungrouped')]),
                                                  len(groups.get('all', []))))
        if findings:
            print('DRIFT (%d):' % len(findings))
            for f in findings:
                print('  - ' + f)
            return 1
        print('EQUAL: same groups, members and managed hostvars')
        return 0
    sys.stdout.write(json.dumps(inv, indent=2, sort_keys=True) + '\n' if a.format == 'json' else im.to_ini(inv))
    return 0


if __name__ == '__main__':
    sys.exit(main())

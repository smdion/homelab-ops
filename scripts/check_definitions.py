#!/usr/bin/env python3
"""Fail if the host model v2 can't reproduce today's definitions, or if the v2 dict breaks its schema. Static: no vault.

Plan Phase 1, PR 4 (homelab-docs tasks/repo-structure-proposal.md §1.1, §3.2). Today's files stay the source; this
check proves one v2 dict carries all of them:

  1. build the v2 dict from vars/definitions/{vm,host,pve,vip,ha}_definitions.yaml and vars/configs/pve_platform.yaml
     (filter_plugins/definitions_views.py definitions_v2_from_legacy)
  2. validate it against scripts/schemas/host_model_v2.schema.json (roles <-> settings blocks, field types)
  3. compute every view (definitions_views) and compare it with today's value, deep equality plus key order:
     vm_definitions, host_definitions, pve_definitions, vip_definitions, ha_resources, pve_pool_exclude_vmids,
     and the three Jinja-derived vars in vm_definitions.yaml (stack_roles, host_roles, all_definitions), which are
     rendered here with placeholder domains

Usage: python3 scripts/check_definitions.py     (exit 1 with a diff when something differs)
"""
import json
import os
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'filter_plugins'))
import definitions_views as dv  # noqa: E402

SCHEMA = os.path.join(ROOT, 'scripts/schemas/host_model_v2.schema.json')
DOMAIN_LOCAL, DOMAIN_EXT = 'home.example', 'example.com'   # placeholders: host_roles is checked structurally


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_constructor('!vault', lambda loader, node: '<vault>')


def _file(rel):
    with open(os.path.join(ROOT, rel)) as f:
        return yaml.load(f, Loader=_Loader) or {}


def legacy():
    """Today's definitions as stored (Jinja strings unrendered)."""
    vm_file = _file('vars/definitions/vm_definitions.yaml')
    return {
        'vm_definitions': vm_file['vm_definitions'],
        'host_definitions': _file('vars/definitions/host_definitions.yaml')['host_definitions'],
        'pve_definitions': _file('vars/definitions/pve_definitions.yaml')['pve_definitions'],
        'vip_definitions': _file('vars/definitions/vip_definitions.yaml')['vip_definitions'],
        'ha_resources': _file('vars/definitions/ha_definitions.yaml')['ha_resources'],
        'pve_pool_exclude_vmids': _file('vars/configs/pve_platform.yaml')['pve_pool_exclude_vmids'],
        '_expressions': {k: vm_file[k] for k in ('stack_roles', '_host_entries', 'host_roles', 'all_definitions')},
    }


def _render_expressions(cur):
    """Today's Jinja-derived vars, rendered from today's (unrendered) definition dicts with placeholder domains."""
    from jinja2.nativetypes import NativeEnvironment
    from ansible.plugins.filter.core import FilterModule as CoreFilters
    from ansible.plugins.filter.mathstuff import FilterModule as MathFilters

    env = NativeEnvironment()
    env.filters.update(CoreFilters().filters())
    env.filters.update(MathFilters().filters())
    ctx = {'vm_definitions': cur['vm_definitions'], 'host_definitions': cur['host_definitions'],
           'vault_domain_local': DOMAIN_LOCAL, 'vault_domain_ext': DOMAIN_EXT}
    out = {}
    for name in ('stack_roles', '_host_entries', 'host_roles', 'all_definitions'):
        out[name] = env.from_string(cur['_expressions'][name]).render(**ctx)
        ctx[name] = out[name]
    return out


def _diff(name, got, want):
    problems = []
    if got == want and (not isinstance(want, dict) or list(got) == list(want)):
        return problems
    if isinstance(want, dict) and isinstance(got, dict):
        if list(got) != list(want) and set(got) == set(want):
            problems.append('%s: key order differs: %s vs %s' % (name, list(got), list(want)))
        for k in sorted(set(want) | set(got)):
            if k not in got:
                problems.append('%s: missing %s' % (name, k))
            elif k not in want:
                problems.append('%s: extra %s' % (name, k))
            elif got[k] != want[k]:
                if isinstance(want[k], dict) and isinstance(got[k], dict):
                    fields = sorted(f for f in set(want[k]) | set(got[k]) if got[k].get(f) != want[k].get(f))
                    problems.append('%s.%s: fields differ: %s' % (name, k, fields))
                else:
                    problems.append('%s.%s: %r != %r' % (name, k, got[k], want[k]))
    else:
        problems.append('%s: %s != %s' % (name, json.dumps(got, default=str)[:300], json.dumps(want, default=str)[:300]))
    return problems


def run():
    """(problems, per-view result, v2) — shared with tests/filter_plugins/test_definitions_views.py."""
    cur = legacy()
    problems, results = [], {}
    try:
        v2 = dv.definitions_v2_from_legacy(cur['vm_definitions'], cur['host_definitions'], cur['pve_definitions'],
                                           cur['vip_definitions'], cur['ha_resources'])
    except ValueError as e:
        return ['v2 build: %s' % e], {}, None

    try:
        import jsonschema
    except ImportError:
        problems.append('jsonschema is not installed (it comes with ansible-lint in CI)')
    else:
        with open(SCHEMA) as f:
            schema = json.load(f)
        for err in sorted(jsonschema.Draft202012Validator(schema).iter_errors(v2), key=lambda e: list(e.path)):
            problems.append('schema: %s: %s' % ('/'.join(str(p) for p in err.path), err.message))

    views = dv.definitions_views(v2, DOMAIN_LOCAL, DOMAIN_EXT)
    expected = dict((k, cur[k]) for k in ('vm_definitions', 'host_definitions', 'pve_definitions', 'vip_definitions',
                                          'ha_resources', 'pve_pool_exclude_vmids'))
    expected.update({k: v for k, v in _render_expressions(cur).items() if not k.startswith('_')})
    for name, want in expected.items():
        p = _diff(name, views[name], want)
        results[name] = not p
        problems += p
    return problems, results, v2


def main():
    problems, results, v2 = run()
    for name, ok in results.items():
        print('  %-24s %s' % (name, 'equal' if ok else 'DIFFERS'))
    if problems:
        print('check_definitions: %d problem(s)' % len(problems))
        for p in problems:
            print('  - ' + p)
        return 1
    print('check_definitions: ok (%d hosts in the v2 model; %d views equal today\'s definitions)'
          % (len(v2['hosts']), len(results)))
    return 0


if __name__ == '__main__':
    sys.exit(main())

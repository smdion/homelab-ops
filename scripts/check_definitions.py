#!/usr/bin/env python3
"""Fail if the host model v2 breaks its schema, or the generated definition files are stale. Static: no vault.

Plan Phase 1, PR 5 + PR 6 (homelab-docs tasks/repo-structure-proposal.md §3.2). vars/definitions/hosts.yaml and the
stack files (vars/definitions/stacks/) are the source; scripts/gen_definitions.py writes vars/definitions/generated/
from them. This check:

  1. applies the profiles, then validates every host against scripts/schemas/host_model_v2.schema.json (roles <->
     settings blocks, field types); a profile may not hold what is one machine's own (definitions_views.PROFILE_FIELDS)
  2. fails when the stack files do not fit together or with hosts.yaml (gen_definitions.join_stacks), or a generated file
     differs from what gen_definitions.py would write now (edit the source, not the generated file)
  3. checks the derived views the schema cannot: VRRP router ids and instances are unique, every vip block has a
     test offset, every ha block's guest has a vmid and no vmid is HA twice, and no hand-kept copy of a derived
     variable is left in a group_vars file that loads later (pve_platform.yaml once held pve_pool_exclude_vmids)
  4. renders the Jinja views in vars/definitions/definition_views.yaml (stack_roles, host_roles, all_definitions)
     from the generated data with placeholder domains and compares them with the Python views
  5. every Guacamole entry (hosts, containers, PiKVM, extra) is in a group of vars/configs/apps/guacamole.yaml and has its
     own name there

Usage: python3 scripts/check_definitions.py     (exit 1 with the problems listed)
"""
import json
import os
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'filter_plugins'))
sys.path.insert(0, os.path.join(ROOT, 'scripts'))
import definitions_views as dv  # noqa: E402
import gen_definitions as gen  # noqa: E402

SCHEMA = os.path.join(ROOT, 'scripts/schemas/host_model_v2.schema.json')
DOMAIN_LOCAL, DOMAIN_EXT = 'home.example', 'example.com'   # placeholders: host_roles is checked structurally


def _file(rel):
    with open(os.path.join(ROOT, rel)) as f:
        return yaml.safe_load(f) or {}


def _render_views(vm, host):
    """The Jinja views of definition_views.yaml, rendered from the generated data with placeholder domains."""
    from jinja2.nativetypes import NativeEnvironment
    from ansible.plugins.filter.core import FilterModule as CoreFilters
    from ansible.plugins.filter.mathstuff import FilterModule as MathFilters

    exprs = _file('vars/definitions/definition_views.yaml')
    env = NativeEnvironment()
    env.filters.update(CoreFilters().filters())
    env.filters.update(MathFilters().filters())
    ctx = {'vm_definitions': vm, 'host_definitions': host,
           'vault_domain_local': DOMAIN_LOCAL, 'vault_domain_ext': DOMAIN_EXT}
    out = {}
    for name in ('stack_roles', '_host_entries', 'host_roles', 'all_definitions'):
        out[name] = env.from_string(exprs[name]).render(**ctx)
        ctx[name] = out[name]
    return out


def guacamole_problems(entries, groups):
    """entries: [(where, guacamole block)]. The sync creates any group it is given and finds an entry by group and name."""
    problems, seen = [], {}
    for where, entry in entries:
        if entry['group'] not in groups:
            problems.append('guacamole: %s is in group %r, not one of guacamole_connection_groups (%s)'
                            % (where, entry['group'], ', '.join(groups)))
        key = (entry['group'], entry['name'])
        if key in seen:
            problems.append('guacamole: %s and %s are both named %r in %s' % (seen[key], where, entry['name'], entry['group']))
        seen[key] = where
    return problems


def _guacamole_entries(hosts, containers, settings):
    from pikvm import pikvm_guac_connections

    pikvm = _file('vars/definitions/pikvm_definitions.yaml')['pikvm_definitions']
    return ([(key, d['guacamole']) for key, d in [*hosts.items(), *containers.items()] if d.get('guacamole')]
            + [('pikvm_definitions', e) for e in pikvm_guac_connections(pikvm)]
            + [('guacamole_extra_connections', e) for e in settings.get('guacamole_extra_connections') or []])


def run(root=ROOT):
    """(problems, number of hosts)."""
    problems = []
    model = gen.load_model(root)

    for name, profile in (model.get('profiles') or {}).items():
        extra = sorted(set(profile) - set(dv.PROFILE_FIELDS))
        if extra:
            problems.append('profile %s: %s cannot be shared, only %s' % (name, extra, ', '.join(dv.PROFILE_FIELDS)))
    try:
        resolved = dv.resolve_profiles(model)
    except ValueError as e:
        return ['profiles: %s' % e], 0

    try:
        import jsonschema
    except ImportError:
        problems.append('jsonschema is not installed (it comes with ansible-lint in CI)')
    else:
        with open(SCHEMA) as f:
            schema = json.load(f)
        for err in sorted(jsonschema.Draft202012Validator(schema).iter_errors(resolved), key=lambda e: list(e.path)):
            problems.append('schema: %s: %s' % ('/'.join(str(p) for p in err.path), err.message))

    try:
        catalog = gen.load_catalog(root)
    except ValueError as e:
        return problems + [str(e)], 0

    for rel, text in gen.render(model, catalog).items():
        try:
            with open(os.path.join(root, rel)) as f:
                current = f.read()
        except FileNotFoundError:
            current = None
        if current != text:
            problems.append('%s is stale: edit vars/definitions/hosts.yaml or vars/definitions/stacks/ and run '
                            'python3 scripts/gen_definitions.py' % rel)

    hosts = resolved['hosts']
    views = gen.build_views(model, catalog, DOMAIN_LOCAL, DOMAIN_EXT)
    for field in ('vrrp_router_id', 'vrrp_instance'):
        seen = {}
        for key, v in views['vip_definitions'].items():
            if v[field] in seen:
                problems.append('vip: %s and %s share %s %s' % (seen[v[field]], key, field, v[field]))
            seen[v[field]] = key
    if sorted(views['docker_test_vip_offsets']) != sorted(views['vip_definitions']):
        problems.append('vip: every vip block needs a test_offset (docker_vip in definition_views.yaml reads it on test VMs)')
    vmids = [r['vmid'] for r in views['ha_resources']]
    for r in views['ha_resources']:
        if r['vmid'] is None:
            problems.append('ha: %s has an ha block but no vmid' % r['name'])
        elif vmids.count(r['vmid']) > 1:
            problems.append('ha: vmid %s is in more than one ha block' % r['vmid'])
    for key in ('pve_pool_exclude_vmids',):
        if key in _file('group_vars/all/30_pve_platform.yaml'):
            problems.append('%s is derived since PR 6: remove it from group_vars/all/30_pve_platform.yaml (it would '
                            'override the generated value)' % key)

    rendered = _render_views(views['vm_definitions'], views['host_definitions'])
    for name in ('stack_roles', 'host_roles', 'all_definitions'):
        if rendered[name] != views[name]:
            problems.append('%s: definition_views.yaml and the Python view disagree' % name)

    guac = _file('vars/configs/apps/guacamole.yaml')
    problems += guacamole_problems(_guacamole_entries(hosts, catalog['container_definitions'], guac),
                                   guac['guacamole_connection_groups'])
    return problems, len(hosts)


def main():
    problems, n = run()
    if problems:
        print('check_definitions: %d problem(s)' % len(problems))
        for p in problems:
            print('  - ' + p)
        return 1
    print('check_definitions: ok (%d hosts in vars/definitions/hosts.yaml; generated files up to date)' % n)
    return 0


if __name__ == '__main__':
    sys.exit(main())

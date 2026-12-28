"""The Ansible inventory, derived from the host model (vars/definitions/hosts.yaml).

Plan Phase 1 PR 7 (homelab-docs tasks/repo-structure-proposal.md §3.2). The core here is shared by
scripts/gen_inventory.py (the generator, today) and the PR 8 inventory plugin (which will import it), so the generated
inventory and the plugin can never disagree.

Rules:
  * a host is in the inventory when its entry lists `groups`; unmanaged hosts and hosts without `groups` are not;
  * its inventory name is its FQDN: `fqdn` if set, else hostname + "." + the domain (local or ext);
  * `inventory: {ansible_host: true}` sets ansible_host to the host's `ip`;
  * `thresholds:` (the host's, else its profile's, per kind) sets the health_* variables of HEALTH_THRESHOLDS, which
    outrank the defaults in vars/configs/health.yaml;
  * every role in `roles:` also puts the host in a `role_<role>` group (D12: the legacy names stay as aliases);
  * every stack in `docker_stacks.stacks` puts the host in a `stack_<name>` group;
  * a group's hosts are in the order of hosts.yaml, which decides the host a serial play takes first, unless
    host_model.inventory.group_order gives the group its own order;
  * host_model.inventory adds groups of groups (group_children), known empty groups and non-machine hosts (localhost).

Domains are passed in (the vault values at run time), so nothing here holds a domain name.
"""

import copy

ROLE_PREFIX = 'role_'
STACK_PREFIX = 'stack_'
# thresholds.<kind>.<level> -> the variable maintain_health reads. memory / cpu page are Beszel's only
# (definitions_views.py PAGE_ALERTS).
HEALTH_THRESHOLDS = {
    ('disk', 'warn'): 'health_disk_warn_pct', ('disk', 'page'): 'health_disk_crit_pct',
    ('memory', 'warn'): 'health_mem_warn_pct', ('cpu', 'load_multiplier'): 'health_cpu_load_multiplier',
}


def _fqdn(entry, domain_local, domain_ext):
    if entry.get('fqdn'):
        return entry['fqdn']
    domain = domain_ext if entry.get('domain') == 'ext' else domain_local
    return '%s.%s' % (entry['hostname'], domain)


def build_inventory(host_model, domain_local, domain_ext, role_groups=True):
    """{'hosts': {name: vars}, 'groups': {group: [hosts]}, 'children': {group: [groups]}, 'keys': {name: key in
    hosts.yaml}} from the host model.

    `host_model` is the dict under `host_model:` (profiles may still be in it; the only inventory
    data they hold is `thresholds`).
    """
    model = host_model or {}
    inv_cfg = model.get('inventory') or {}
    hosts, groups = {}, {}

    def add(group, host):
        groups.setdefault(group, [])
        if host not in groups[group]:
            groups[group].append(host)

    names = {}
    for key, e in (model.get('hosts') or {}).items():
        if not e.get('groups') or e.get('unmanaged'):
            continue
        name = names[key] = _fqdn(e, domain_local, domain_ext)
        hvars = {}
        if (e.get('inventory') or {}).get('ansible_host'):
            if not e.get('ip'):
                raise ValueError('host %s: inventory.ansible_host is true but it has no ip' % key)
            hvars['ansible_host'] = e['ip']
        shared = ((model.get('profiles') or {}).get(e.get('profile')) or {}).get('thresholds') or {}
        for kind, levels in {**shared, **(e.get('thresholds') or {})}.items():
            hvars.update({HEALTH_THRESHOLDS[(kind, level)]: value for level, value in levels.items()
                          if (kind, level) in HEALTH_THRESHOLDS})
        hosts[name] = hvars
        for g in e['groups']:
            add(g, name)
        if role_groups:
            for r in e.get('roles') or []:
                add(ROLE_PREFIX + r, name)
        for s in (e.get('docker_stacks') or {}).get('stacks') or []:
            add(STACK_PREFIX + s, name)

    for name, x in (inv_cfg.get('extra_hosts') or {}).items():
        hosts[name] = copy.deepcopy(x.get('vars') or {})
        for g in x.get('groups') or []:
            add(g, name)

    for g, keys in (inv_cfg.get('group_order') or {}).items():
        # A host missing here comes last and a stale name is skipped: neither may cost every playbook its inventory.
        # tests/filter_plugins/test_inventory_model.py fails on both.
        members = groups.get(g, [])
        order = [names[key] for key in dict.fromkeys(keys) if names.get(key) in members]
        if members:
            groups[g] = order + [h for h in members if h not in order]

    for g in inv_cfg.get('empty_groups') or []:
        groups.setdefault(g, [])

    children = {g: list(kids) for g, kids in (inv_cfg.get('group_children') or {}).items()}
    for kids in children.values():
        for k in kids:
            groups.setdefault(k, [])
    return {'hosts': hosts, 'groups': groups, 'children': children, 'keys': {name: key for key, name in names.items()}}


def flat_groups(inv):
    """{group: sorted hosts} with children expanded (what Ansible's `groups` magic variable shows)."""
    out = {g: set(h) for g, h in inv['groups'].items()}

    def members(g, seen=()):
        if g in seen:
            raise ValueError('inventory: group cycle at %s' % g)
        s = set(inv['groups'].get(g, []))
        for k in inv['children'].get(g, []):
            s |= members(k, seen + (g,))
        return s

    for g in inv['children']:
        out[g] = members(g)
    return {g: sorted(h) for g, h in out.items()}


def to_ini(inv):
    """The inventory as Ansible INI text (the format of today's inventory.yaml)."""
    lines = ['# GENERATED by scripts/gen_inventory.py from vars/definitions/hosts.yaml — do not edit.', '']
    for g in sorted(inv['groups']):
        if g in inv['children'] and not inv['groups'][g]:
            continue
        lines.append('[%s]' % g)
        for h in inv['groups'][g]:
            hv = inv['hosts'].get(h) or {}
            lines.append(' '.join([h] + ['%s=%s' % (k, hv[k]) for k in sorted(hv)]))
        lines.append('')
    for g in sorted(inv['children']):
        lines.append('[%s:children]' % g)
        lines.extend(inv['children'][g])
        lines.append('')
    return '\n'.join(lines)


def inventory_drift(generated, live_groups, live_hostvars, ignore_prefix=ROLE_PREFIX):
    """Findings (names and kinds only, never values) between the generated inventory and the live one.

    live_groups: Ansible's `groups` (children already expanded, with `all`); live_hostvars: Ansible's `hostvars`, or
    {host: vars}; only the vars the generator manages are read (ansible_host, ansible_connection). role_* groups
    exist only in the generated inventory until PR 8, so they are not compared. A group empty on both sides is equal.
    """
    gen = flat_groups(generated)
    findings = []
    live = {g: sorted(h or []) for g, h in (live_groups or {}).items() if g not in ('all', 'ungrouped')}
    for g in sorted(set(gen) | set(live)):
        if ignore_prefix and g.startswith(ignore_prefix):
            continue
        a, b = set(gen.get(g, [])), set(live.get(g, []))
        if a == b:
            continue
        if g not in live and a:
            findings.append('group %s: only in the generated inventory (%d host(s))' % (g, len(a)))
        elif g not in gen and b:
            findings.append('group %s: only in the live inventory (%d host(s))' % (g, len(b)))
        else:
            for h in sorted(a - b):
                findings.append('group %s: %s only in the generated inventory' % (g, h))
            for h in sorted(b - a):
                findings.append('group %s: %s only in the live inventory' % (g, h))
    managed = ('ansible_host', 'ansible_connection')
    live_hosts = set((live_groups or {}).get('all') or [])
    live_hostvars = live_hostvars or {}
    for h in sorted(set(generated['hosts']) | live_hosts):
        gv = {k: v for k, v in (generated['hosts'].get(h) or {}).items() if k in managed}
        hv = live_hostvars[h] if h in live_hosts and h in live_hostvars else {}
        lv = {k: hv.get(k) for k in managed if hv.get(k) not in (None, '')}
        for k in managed:
            if (k in gv) != (k in lv):
                findings.append('host %s: %s set only in the %s inventory' % (h, k, 'generated' if k in gv else 'live'))
            elif k in gv and str(gv[k]) != str(lv[k]):
                findings.append('host %s: %s differs' % (h, k))
    return findings


def inventory_summary(inv):
    """Counts for reports: legacy groups (role_* excluded), hosts, hosts with ansible_host."""
    legacy = [g for g in flat_groups(inv) if not g.startswith(ROLE_PREFIX)]
    return {'groups': len(legacy), 'role_groups': len(flat_groups(inv)) - len(legacy), 'hosts': len(inv['hosts']),
            'ansible_host': sum(1 for v in inv['hosts'].values() if 'ansible_host' in v)}


def inventory_equality_row(findings, inv):
    """The maintain_health CHECK 40 row: a warning naming each difference, ok when generated == live.

    Report only: the plugin (PR 8) waits for a week of ok rows (plan D6).
    """
    findings = list(findings or [])
    if findings:
        return {'check_name': 'inventory_equality', 'status': 'warning',
                'value': '%d difference(s) from hosts.yaml' % len(findings), 'detail': '; '.join(findings)[:500]}
    s = inventory_summary(inv)
    return {'check_name': 'inventory_equality', 'status': 'ok',
            'value': 'generated == live (%d groups, %d hosts)' % (s['groups'], s['hosts']), 'detail': ''}


class FilterModule:
    def filters(self):
        return {
            'homelab_inventory': build_inventory,
            'homelab_inventory_drift': inventory_drift,
            'inventory_equality_row': inventory_equality_row,
        }

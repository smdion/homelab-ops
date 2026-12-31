"""The Ansible inventory, derived from the host model (vars/definitions/hosts.yaml).

Used by the inventory plugin (inventory_plugins/homelab_definitions.py), which builds the inventory of every run. To see
that inventory: `ansible-inventory --graph` or `--list` (needs the vault).

Rules:
  * a host is in the inventory when its entry lists `groups`; unmanaged hosts and hosts without `groups` are not;
  * its inventory name is its FQDN: `fqdn` if set, else hostname + "." + the domain (local or ext);
  * `inventory: {ansible_host: true}` sets ansible_host to the host's `ip`;
  * a host's profile counts as its own fields;
  * `thresholds:` sets the health_* variables of HEALTH_THRESHOLDS, which
    outrank the defaults in group_vars/all/40_health.yaml;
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

    `host_model` is the dict under `host_model:` with its profiles applied (definitions_views.resolve_profiles). One that
    still has them is refused: a host that gets its groups from a profile would be missing without a word.
    """
    model = host_model or {}
    left = [key for key, e in (model.get('hosts') or {}).items() if 'profile' in e]
    if left:
        raise ValueError('apply the profiles first (resolve_profiles): %s' % ', '.join(left))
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
        for kind, levels in (e.get('thresholds') or {}).items():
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


class FilterModule:
    """No filters: the module is here so the inventory plugin and the tests import it like its neighbours."""

    def filters(self):
        return {}

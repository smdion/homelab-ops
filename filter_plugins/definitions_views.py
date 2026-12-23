"""Host model v2: one entry per machine, and the views that compute today's definitions from it.

Plan Phase 1, PR 4 (homelab-docs tasks/repo-structure-proposal.md §1.1 and §3.2). No data moves in this PR: today's
files stay the source, and this module only proves that a single v2 dict can reproduce all of them.

v2 shape (validated by scripts/schemas/host_model_v2.schema.json):

    {"hosts": {<key>: {
        # identity
        "hostname": "core",                  # short name; the FQDN is derived (see fqdn below)
        "domain": "local" | "ext",           # local -> vault_vm_search_domain, ext -> vault_domain_ext (default local)
        "fqdn": "...",                       # only when the FQDN is not hostname + domain (templated test slots)
        "ip": "...", "mac": "...",
        "platform": "pve_vm" | "pve_lxc" | "bare_metal" | "cloud" | "appliance" | "external",
        "unmanaged": "<reason>",             # optional: never built / hand-built; builds and syncs skip it
        "groups": [...],                     # today's inventory_groups (transitional, PR 8 derives them)
        "roles": [...],                      # what is converged or reported on the machine
        # one settings block per role (only the roles listed in roles:)
        "pve_guest": {...}, "pve_lxc": {...}, "pve_hardware": {...}, "pve_node": {...},
        "base": {...}, "firewall": {...}, "nfs": {...}, "vip": {...},
        "node_runtime": {...}, "postgres_test": {...}, "docker_stacks": {...}, "unraid_host": {...},
        # registrations, read by the localhost reconcilers across all hosts (unchanged shapes)
        "beszel": {...}, "dozzle": {...}, "guacamole": {...}, "unifi": {...}, "proxy": {...} | [...], "backup": {...},
    }}}

Views (definitions_views):
  vm_definitions          hosts with role pve_guest (IaC-built Proxmox guests)
  host_definitions        every host without pve_guest (bare metal, unRAID, VPS, appliances, adopted guests)
  pve_definitions         hosts with role pve_node
  vip_definitions         hosts with a vip block
  ha_resources            hosts whose pve_guest / pve_hardware block has ha
  pve_pool_exclude_vmids  cluster guests (not on a standalone node) with backup.none and no VLAN tag
  stack_roles, all_definitions, host_roles (the last needs the two domain names)

definitions_v2_from_legacy builds the v2 dict from today's files. It exists for the proof (tests and
scripts/check_definitions.py); PR 5 replaces today's files with v2 data and drops it.
"""

import copy
import re

ROLE_ORDER = [
    'pve_guest', 'pve_lxc', 'pve_hardware', 'pve_node', 'base', 'firewall', 'docker_host', 'nfs', 'vip',
    'node_runtime', 'postgres_test', 'docker_stacks', 'unraid_host',
]
ROLE_BLOCKS = [r for r in ROLE_ORDER if r != 'docker_host']   # docker_host has no settings yet
REGISTRATIONS = ['beszel', 'dozzle', 'guacamole', 'unifi', 'proxy', 'backup']

# vm_definitions field -> v2 path. Identity fields map to a one-element path; role settings to (block, field).
VM_FIELDS = {
    'vm_ip': ('ip',), 'vm_mac': ('mac',), 'unmanaged': ('unmanaged',), 'inventory_groups': ('groups',),
    'vm_id': ('pve_guest', 'vmid'), 'vm_name': ('pve_guest', 'name'), 'vm_cores': ('pve_guest', 'cores'),
    'vm_sockets': ('pve_guest', 'sockets'), 'vm_memory_mb': ('pve_guest', 'memory_mb'),
    'vm_disk_gb': ('pve_guest', 'disk_gb'), 'vm_cpu_type': ('pve_guest', 'cpu_type'),
    'vm_protection': ('pve_guest', 'protection'), 'vm_onboot': ('pve_guest', 'onboot'),
    'vm_cpu_units': ('pve_guest', 'cpu_units'), 'pve_target_node': ('pve_guest', 'node'),
    'pve_storage': ('pve_guest', 'storage'), 'pve_args': ('pve_guest', 'args'),
    'vm_vlan_tag': ('pve_guest', 'vlan_tag'), 'vm_gateway': ('pve_guest', 'gateway'),
    'vnc_display': ('pve_guest', 'vnc_display'),
    'deploy_ssh_key': ('base', 'deploy_ssh_key'), 'extra_apt_packages': ('base', 'extra_packages'),
    'install_docker': ('base', 'install_docker'), 'install_desktop': ('base', 'install_desktop'),
    'ufw_rules': ('firewall', 'rules'),
    'nfs_exports': ('nfs', 'exports'), 'nfs_mounts': ('nfs', 'mounts'),
    'node_version': ('node_runtime', 'node_version'), 'pnpm_version': ('node_runtime', 'pnpm_version'),
    'postgres_test_db': ('postgres_test', 'db'),
    'stacks': ('docker_stacks', 'stacks'),
}
HOST_FIELDS = {
    'inventory_groups': ('groups',),
    'apt_repos': ('base', 'apt_repos'), 'packages': ('base', 'packages'), 'routes': ('base', 'routes'),
    'file_edits': ('base', 'file_edits'),
    'unraid_containers': ('unraid_host', 'containers'),
    'stacks': ('docker_stacks', 'stacks'),
    'lxc': ('pve_lxc',),            # the whole block
    'vm_hardware': ('pve_hardware',),
}
PVE_FIELDS = {
    'node_ip': ('ip',),
    'guacamole': ('pve_node', 'guacamole'),   # today pve_definitions carries its own Guacamole entry (PR 5, D9)
    'standalone': ('pve_node', 'standalone'), 'api_host': ('pve_node', 'api_host'),
    'api_user': ('pve_node', 'api_user'), 'api_token_id': ('pve_node', 'api_token_id'),
    'api_token_secret': ('pve_node', 'api_token_secret'), 'storage': ('pve_node', 'storage'),
}
VIP_FIELDS = {'vrrp_router_id': 'router_id', 'vrrp_instance': 'instance', 'vip': 'address'}

# Platforms today's files don't say for the host-only entries (no role block implies one). The rest are proxy
# targets that are not machines of their own (plex/metube: containers on liberty), platform "external".
PLATFORM_HINTS = {
    'backup': 'bare_metal',      # Proxmox Backup Server
    'pikvm': 'appliance', 'synology': 'appliance', 'coffee_host': 'appliance',
    'testunraid': 'bare_metal',  # test rig
}

DOMAIN_VARS = {'local': 'vault_vm_search_domain', 'ext': 'vault_domain_ext'}
_FQDN_RE = re.compile(r'^([A-Za-z0-9-]+)\.\{\{ (vault_vm_search_domain|vault_domain_ext) \}\}$')


def _derived_fqdn(entry):
    """The FQDN today's files spell out: hostname + the domain variable, unless an explicit fqdn overrides it."""
    if 'fqdn' in entry:
        return entry['fqdn']
    return '%s.{{ %s }}' % (entry['hostname'], DOMAIN_VARS[entry.get('domain', 'local')])


def _split_fqdn(fqdn):
    m = _FQDN_RE.match(str(fqdn))
    if not m:
        return {'fqdn': fqdn}
    return {'hostname': m.group(1), 'domain': 'local' if m.group(2) == 'vault_vm_search_domain' else 'ext'}


def _put(entry, path, value):
    if len(path) == 1:
        if path[0] in entry and entry[path[0]] != value:
            raise ValueError('conflicting values for %s' % path[0])
        entry[path[0]] = copy.deepcopy(value)
    else:
        entry.setdefault(path[0], {})[path[1]] = copy.deepcopy(value)


def _merge_order(*sequences):
    """One key order consistent with every given sequence (a stable topological merge, earliest-first)."""
    pref = []
    for seq in sequences:
        for k in seq:
            if k not in pref:
                pref.append(k)
    before = {k: set() for k in pref}
    for seq in sequences:
        for a, b in zip(seq, seq[1:]):
            if a != b:
                before[b].add(a)
    out, done = [], set()
    while len(out) < len(pref):
        ready = [k for k in pref if k not in done and before[k] <= done]
        if not ready:
            raise ValueError('the definition files order their keys inconsistently: %s' % [k for k in pref if k not in done])
        out.append(ready[0])
        done.add(ready[0])
    return out


def _roles_for(entry):
    roles = [r for r in ROLE_BLOCKS if r in entry]
    if 'docker_stacks' in entry:
        roles.insert(roles.index('docker_stacks'), 'docker_host')
    return [r for r in ROLE_ORDER if r in roles]


def definitions_v2_from_legacy(vm_definitions, host_definitions, pve_definitions=None, vip_definitions=None,
                               ha_resources=None):
    """Build the v2 dict from today's files (the proof's input; PR 5 makes v2 the stored form)."""
    pve_definitions = pve_definitions or {}
    vip_definitions = vip_definitions or {}
    ha_resources = ha_resources or []
    overlap = set(vm_definitions) & set(host_definitions)
    if overlap:
        raise ValueError('keys in both vm_definitions and host_definitions: %s' % sorted(overlap))
    hosts = {}

    for key, src in vm_definitions.items():
        e = dict(_split_fqdn(src['vm_hostname']), platform='pve_vm')
        for f, v in src.items():
            if f == 'vm_hostname':
                continue
            if f in REGISTRATIONS:
                e[f] = copy.deepcopy(v)
            elif f in VM_FIELDS:
                _put(e, VM_FIELDS[f], v)
            else:
                raise ValueError('vm_definitions.%s: unmapped field %s' % (key, f))
        e.setdefault('pve_guest', {})
        hosts[key] = e

    for key, src in host_definitions.items():
        e = dict(_split_fqdn(src['vm_hostname']))
        for f, v in src.items():
            if f == 'vm_hostname':
                continue
            if f in REGISTRATIONS:
                e[f] = copy.deepcopy(v)
            elif f in HOST_FIELDS:
                _put(e, HOST_FIELDS[f], v)
            else:
                raise ValueError('host_definitions.%s: unmapped field %s' % (key, f))
        hosts[key] = e

    for key, src in pve_definitions.items():
        e = hosts.setdefault(key, {})
        derived = dict(_split_fqdn(src['node_fqdn']))
        for k, v in derived.items():
            if k in e and e[k] != v:
                raise ValueError('pve_definitions.%s: node_fqdn disagrees with host_definitions' % key)
            e[k] = v
        e.setdefault('pve_node', {})
        for f, v in src.items():
            if f == 'node_fqdn':
                continue
            if f not in PVE_FIELDS:
                raise ValueError('pve_definitions.%s: unmapped field %s' % (key, f))
            _put(e, PVE_FIELDS[f], v)

    for key, src in vip_definitions.items():
        if key not in hosts:
            raise ValueError('vip_definitions.%s: no such host' % key)
        hosts[key]['vip'] = {VIP_FIELDS[f]: copy.deepcopy(v) for f, v in src.items()}

    for res in ha_resources:
        key = res['name']
        e = hosts.get(key)
        block = None if e is None else ('pve_guest' if 'pve_guest' in e else 'pve_hardware' if 'pve_hardware' in e else None)
        if block is None:
            raise ValueError('ha_resources: %s is not a Proxmox guest in the definitions' % key)
        if str(e[block].get('vmid')) != str(res['vmid']):
            raise ValueError('ha_resources: %s vmid %s != definitions %s' % (key, res['vmid'], e[block].get('vmid')))
        e[block]['ha'] = {'state': res['state']}

    for key, e in hosts.items():
        if 'platform' not in e:
            e['platform'] = ('pve_lxc' if 'pve_lxc' in e else 'pve_vm' if 'pve_hardware' in e
                             else 'bare_metal' if 'pve_node' in e or 'unraid_host' in e
                             else 'cloud' if e.get('domain') == 'ext'
                             else PLATFORM_HINTS.get(key, 'external'))
        e['roles'] = _roles_for(e)

    order = _merge_order(list(host_definitions), list(vm_definitions), list(pve_definitions), list(vip_definitions),
                         [r['name'] for r in ha_resources])
    return {'hosts': {k: hosts[k] for k in order}}


# ── Views ────────────────────────────────────────────────────────────────────────────────────────────────────────


def _vm_view(e):
    out = {'vm_hostname': _derived_fqdn(e)}
    for f, path in VM_FIELDS.items():
        cur = e
        for p in path:
            if not isinstance(cur, dict) or p not in cur:
                break
            cur = cur[p]
        else:
            out[f] = copy.deepcopy(cur)
    for r in REGISTRATIONS:
        if r in e:
            out[r] = copy.deepcopy(e[r])
    return out


def _host_view(e):
    out = {'vm_hostname': _derived_fqdn(e)}
    for f, path in HOST_FIELDS.items():
        if len(path) == 1:
            if path[0] in e:
                block = copy.deepcopy(e[path[0]])
                if isinstance(block, dict):
                    block.pop('ha', None)     # ha lives with the guest block in v2; today it is ha_resources
                out[f] = block
        elif path[0] in e and path[1] in e[path[0]]:
            out[f] = copy.deepcopy(e[path[0]][path[1]])
    for r in REGISTRATIONS:
        if r in e:
            out[r] = copy.deepcopy(e[r])
    return out


def _pve_view(e):
    out = {'node_ip': copy.deepcopy(e['ip']), 'node_fqdn': _derived_fqdn(e)}
    for f, (block, field) in ((f, p) for f, p in PVE_FIELDS.items() if len(p) == 2):
        if field in e.get(block, {}):
            out[f] = copy.deepcopy(e[block][field])
    return out


def _ha_block(e):
    for b in ('pve_guest', 'pve_hardware'):
        if isinstance(e.get(b), dict) and 'ha' in e[b]:
            return e[b]
    return None


def definitions_views(v2, domain_local=None, domain_ext=None):
    """Every legacy definition view, computed from one v2 dict. host_roles only when both domains are given."""
    hosts = (v2 or {}).get('hosts', {})
    vm = {k: _vm_view(e) for k, e in hosts.items() if 'pve_guest' in e.get('roles', [])}
    host = {k: _host_view(e) for k, e in hosts.items() if 'pve_guest' not in e.get('roles', [])}
    pve = {k: _pve_view(e) for k, e in hosts.items() if 'pve_node' in e.get('roles', [])}
    vip = {k: {f: copy.deepcopy(e['vip'][v]) for f, v in VIP_FIELDS.items() if v in e['vip']}
           for k, e in hosts.items() if 'vip' in e}
    ha = []
    for k, e in hosts.items():
        b = _ha_block(e)
        if b is not None:
            ha.append({'vmid': b['vmid'], 'name': k, 'state': b['ha']['state']})

    standalone = {k for k, p in pve.items() if p.get('standalone')}
    cluster_nodes = set(pve) - standalone
    exclude = [v['vm_id'] for v in vm.values()
               if 'none' in (v.get('backup') or {}) and 'vm_vlan_tag' not in v
               and v.get('pve_target_node') in cluster_nodes]

    stacks_items = ([(k, v) for k, v in vm.items() if 'stacks' in v]
                    + [(k, v) for k, v in host.items() if 'stacks' in v])
    stack_roles = {k: v['stacks'] for k, v in stacks_items}
    all_defs = dict(vm)
    all_defs.update(host)

    out = {
        'vm_definitions': vm, 'host_definitions': host, 'pve_definitions': pve, 'vip_definitions': vip,
        'ha_resources': ha, 'pve_pool_exclude_vmids': exclude, 'stack_roles': stack_roles,
        'all_definitions': all_defs,
    }
    if domain_local is not None and domain_ext is not None:
        entries = ([(k, v) for k, v in vm.items() if 'vm_vlan_tag' not in v and 'stacks' in v]
                   + [(k, v) for k, v in host.items() if 'stacks' in v])
        roles = {'%s.%s' % (k, domain_local): k for k, _ in entries}
        roles.update({'%s.%s' % (k, domain_ext): k for k, _ in entries})
        out['host_roles'] = roles
    return out


class FilterModule:
    def filters(self):
        return {
            'definitions_views': definitions_views,
            'definitions_v2_from_legacy': definitions_v2_from_legacy,
        }

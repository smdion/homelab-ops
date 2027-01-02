"""Host model v2: one entry per machine, and the views that compute today's definitions from it.

The stored form is vars/definitions/hosts.yaml (`host_model:`); filter_plugins/definitions.py makes the lists the plays
read from these views.

v2 shape (validated by scripts/schemas/host_model_v2.schema.json, after resolve_profiles):

    {"profiles": {<name>: {<PROFILE_FIELDS>}},   # shared settings; a host takes one with "profile": <name>
     "hosts": {<key>: {
        # identity
        "hostname": "core",                  # short name; the FQDN is derived (see fqdn below)
        "domain": "local" | "ext",           # local -> vault_vm_search_domain, ext -> vault_domain_ext (default local)
        "fqdn": "...",                       # only when the FQDN is not hostname + domain (templated test slots)
        "ip": "...", "mac": "...",
        "platform": "pve_vm" | "pve_lxc" | "bare_metal" | "cloud" | "appliance" | "external",
        "unmanaged": "<reason>",             # optional: never built / hand-built; builds and syncs skip it
        "parked": true, "parked_reason": "<reason>",  # optional: off on purpose and left alone (never on_demand)
        "groups": [...],                     # its inventory groups (inventory_model.py); in no view
        "roles": [...],                      # what the setup does on the machine; not listed = not applied
        # one settings block per role (only the roles listed in roles:)
        "pve_guest": {...}, "pve_lxc": {...}, "pve_hardware": {...}, "pve_node": {...},
        "base": {...}, "firewall": {...}, "nfs": {...}, "vip": {...}, "crowdsec_bouncer": {...},
        "node_runtime": {...}, "postgres_test": {...}, "docker_stacks": {...}, "unraid_host": {...},
        "thresholds": {"disk": {"warn", "page"}, "memory": {"warn", "page"}, "cpu": {"page", "load_multiplier"}},
                                             # optional: exceptions to group_vars/all/38_monitoring_thresholds.yaml
        # registrations, read by the localhost reconcilers across all hosts (unchanged shapes)
        "beszel": {...}, "dozzle": {...}, "guacamole": {...}, "unifi": {...}, "proxy": {...} | [...], "backup": {...},
    }}}

Views (definitions_views):
  vm_definitions          hosts with role pve_guest (IaC-built Proxmox guests)
  host_definitions        every host without pve_guest (bare metal, unRAID, VPS, appliances, adopted guests)
  pve_definitions         hosts with role pve_node
  vip_definitions         hosts with a vip block
  docker_test_vip_offsets the same hosts' vip.test_offset (last octet of the VIP on a test VM's subnet)
  ha_resources            hosts whose pve_guest / pve_hardware block has ha
  pve_pool_exclude_vmids  cluster guests (not on a standalone node) with backup.none and no VLAN tag
  host_ips                every host's literal ip by host key (PR 16: pve_cluster.yaml names hosts, not addresses)
  form_lists              the choices of the drop-downs in Semaphore (vars/configs/semaphore_templates.yaml, `survey`)
  stack_roles             every host with stacks -> its stacks in deploy order
  all_definitions         vm_definitions and host_definitions in one
  arr_local_urls          Sonarr and Radarr as scripts on liberty itself reach them, from liberty's media proxy locations
  dozzle_remote_agent_env "address:7007,..." of every `dozzle: {role: agent}`, for the hub. Address: dozzle.address, else
                          the VIP (stable when a VM is rebuilt), else the proxy upstream_ip (unRAID)
With the two domain names also:
  host_roles              full host name, in either domain -> its key, for hosts with stacks; no test VMs
  stack_assignments       the same names -> their stacks, for a play that asks about other hosts (which one has this
                          stack?). A host's own list is host_stacks

PR 5 rules: a host-only entry's proxy entries take its `ip` as upstream_ip unless they set their own (D2); a PVE
node's node_ip is its `ip`; pve_definitions carries no Guacamole entry (D9: the host's own registration is the one).
"""

import copy

ROLE_ORDER = [
    'pve_guest', 'pve_lxc', 'pve_hardware', 'pve_node', 'base', 'firewall', 'docker_host', 'nfs', 'vip',
    'crowdsec_bouncer', 'node_runtime', 'postgres_test', 'docker_stacks', 'iventoy', 'amp', 'unraid_host',
]
ROLE_BLOCKS = [r for r in ROLE_ORDER if r not in ('docker_host', 'iventoy', 'amp')]   # these have no settings
REGISTRATIONS = ['beszel', 'dozzle', 'guacamole', 'unifi', 'proxy', 'backup']
# What a profile may hold. Not a machine's own name, addresses, state, or its proxy, Guacamole and UniFi entries.
PROFILE_FIELDS = ['domain', 'platform', 'inventory', 'groups', 'roles', 'thresholds', *ROLE_BLOCKS,
                  'beszel', 'dozzle', 'backup']
DOZZLE_AGENT_PORT = 7007
PAGE_ALERTS = {'cpu': 'CPU', 'memory': 'Memory', 'disk': 'Disk'}   # thresholds.<kind>.page -> beszel.alerts.<name>

# vm_definitions field -> v2 path. Identity fields map to a one-element path; role settings to (block, field).
VM_FIELDS = {
    'vm_ip': ('ip',), 'vm_mac': ('mac',), 'unmanaged': ('unmanaged',), 'roles': ('roles',),
    'parked': ('parked',), 'parked_reason': ('parked_reason',),
    'vm_id': ('pve_guest', 'vmid'), 'vm_name': ('pve_guest', 'name'), 'vm_cores': ('pve_guest', 'cores'),
    'vm_sockets': ('pve_guest', 'sockets'), 'vm_memory_mb': ('pve_guest', 'memory_mb'),
    'vm_disk_gb': ('pve_guest', 'disk_gb'), 'vm_cpu_type': ('pve_guest', 'cpu_type'),
    'vm_protection': ('pve_guest', 'protection'), 'vm_onboot': ('pve_guest', 'onboot'),
    'vm_cpu_units': ('pve_guest', 'cpu_units'), 'pve_target_node': ('pve_guest', 'node'),
    'pve_storage': ('pve_guest', 'storage'), 'pve_args': ('pve_guest', 'args'),
    'vm_vlan_tag': ('pve_guest', 'vlan_tag'), 'vm_gateway': ('pve_guest', 'gateway'),
    'vnc_display': ('pve_guest', 'vnc_display'),
    'deploy_ssh_key': ('base', 'deploy_ssh_key'), 'extra_apt_packages': ('base', 'extra_packages'),
    'install_desktop': ('base', 'install_desktop'), 'editor': ('base', 'editor'),
    'ufw_rules': ('firewall', 'rules'),
    'nfs_exports': ('nfs', 'exports'), 'nfs_mounts': ('nfs', 'mounts'),
    'node_version': ('node_runtime', 'node_version'), 'pnpm_version': ('node_runtime', 'pnpm_version'),
    'postgres_test_db': ('postgres_test', 'db'),
    'stacks': ('docker_stacks', 'stacks'),
}
HOST_FIELDS = {
    'roles': ('roles',),
    'parked': ('parked',), 'parked_reason': ('parked_reason',),   # tasks/pve/parked_hosts.yaml reads parked: true
    'extra_apt_packages': ('base', 'extra_packages'), 'crowdsec_bouncer': ('crowdsec_bouncer',),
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
    'wol_mac': ('pve_node', 'wol_mac'), 'ups': ('pve_node', 'ups'),   # PR 16: reported by maintain_pve (pve_cluster)
    'offline_cpus': ('pve_node', 'offline_cpus'),
}
VIP_FIELDS = {'vrrp_router_id': 'router_id', 'vrrp_instance': 'instance', 'vip': 'address'}

DOMAIN_VARS = {'local': 'vault_vm_search_domain', 'ext': 'vault_domain_ext'}


def _derived_fqdn(entry):
    """The FQDN today's files spell out: hostname + the domain variable, unless an explicit fqdn overrides it."""
    if 'fqdn' in entry:
        return entry['fqdn']
    return '%s.{{ %s }}' % (entry['hostname'], DOMAIN_VARS[entry.get('domain', 'local')])


# ── Views ────────────────────────────────────────────────────────────────────────────────────────────────────────


def _registrations(e):
    """The host's registrations; its thresholds' page levels become the Beszel alerts of the same name (plan O3).

    The other half of `thresholds` (what maintain_health reads) reaches the host as inventory variables:
    inventory_model.py HEALTH_THRESHOLDS.
    """
    out = {r: copy.deepcopy(e[r]) for r in REGISTRATIONS if r in e}
    pages = {alert: e['thresholds'][kind]['page'] for kind, alert in PAGE_ALERTS.items()
             if 'page' in e.get('thresholds', {}).get(kind, {})}
    if pages and 'beszel' in out:
        out['beszel']['alerts'] = {**out['beszel'].get('alerts', {}), **pages}
    return out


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
    out.update(_registrations(e))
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
    out.update(_registrations(e))
    # D2: a host's ip is stored once; its proxy entries take it as upstream_ip unless they set their own.
    if 'proxy' in out and 'ip' in e:
        for p in (out['proxy'] if isinstance(out['proxy'], list) else [out['proxy']]):
            p.setdefault('upstream_ip', e['ip'])
    # D2: an LXC has no proxy entry to carry its address, so its Beszel registration takes the host ip (bgw-syslog).
    if e.get('platform') == 'pve_lxc' and 'ip' in e and isinstance(out.get('beszel'), dict):
        out['beszel'].setdefault('address', e['ip'])
    # A host with a UniFi record and a mac of its own gets both addresses in the record.
    if 'mac' in e and 'ip' in e and isinstance(out.get('unifi'), dict):
        out['unifi'].setdefault('mac', e['mac'])
        out['unifi'].setdefault('ip', e['ip'])
    return out


def resolve_profiles(model):
    """The v2 model with every `profile:` applied. The host's own fields win: field by field in a block, a list as a whole."""
    model = copy.deepcopy(model or {})
    profiles = model.pop('profiles', {}) or {}
    for key, e in model.get('hosts', {}).items():
        name = e.pop('profile', None)
        if name is None:
            continue
        if name not in profiles:
            raise ValueError('host %s: unknown profile %s' % (key, name))
        for block, settings in profiles[name].items():
            if isinstance(settings, dict):
                merged = copy.deepcopy(settings)
                merged.update(e.get(block) or {})
                e[block] = merged
            else:
                e.setdefault(block, copy.deepcopy(settings))
    return model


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


def form_lists(hosts):
    """The machines each kind of job can be started for, in the order of hosts.yaml:
      setup       Apply — Host: what the host setup applies to, without the hosts IaC leaves alone (unmanaged)
      build       Build — Ubuntu [VM]: every VM with the base role; unmanaged ones too, those are built when wanted
      amp_vms     the AMP machines Build — Ubuntu [VM] can try on a test VM (role)
      amp_hosts   whose game servers a new AMP can take over (restore_host, a host name)
      stack_vms   the VMs with Docker stacks (a rebuild, all stacks of a machine)
      stack_hosts every machine with Docker stacks, the VPS too
      pve_nodes   Build — Proxmox [Node]
      image_vms   the VMs with a nightly image on the backup server (Restore — VM [Image])
      guests      every VM and container on Proxmox (Retire — VM), without what IaC leaves alone (unmanaged)
      hardware_guests  the same, with the hosts whose VM size is checked too (Maintain — VM [Hardware])
      user_scripts     every entry of the unRAID User Scripts plugin, shown with its server (Deploy — unRAID [User Scripts])
    The lists for "Only this machine" (only_host) hold host names, not keys, and follow the inventory groups of the job:
      docker_hosts, ubuntu_hosts   the weekly updates
      docker_backup_hosts          Backup — Docker, which leaves dev out
      proxmox_hosts, unraid_hosts  every Proxmox machine; both unRAID servers
      config_hosts                 Backup — Servers [Config]
      restore_hosts                Restore — Files [Host] (restore_host): every kind it offers
    tests/unit/test_check_semaphore_templates.py compares them with the hosts the jobs really cover.
    The lists of stacks and unRAID containers need the container catalogs, the list of apps app_definitions:
    container_choices and app_choices below.
    """
    def pick(role, *more, also=lambda k, e: True):
        return [k for k, e in hosts.items() if {role, *more} <= set(e.get('roles', [])) and also(k, e)]

    def in_groups(*groups, leave_out='-'):
        return [e['hostname'] for k, e in hosts.items()
                if set(groups) & set(e.get('groups') or []) and not e.get('unmanaged') and k != leave_out]
    return {
        'docker_hosts': in_groups('docker_run', 'docker_stacks'),
        'docker_backup_hosts': in_groups('docker_run', 'docker_stacks', leave_out='dev'),
        'ubuntu_hosts': in_groups('ubuntu', 'debian', 'ledgr_runners'),
        'proxmox_hosts': in_groups('pve', 'pve_standalone', 'pbs', 'pdm'),
        'unraid_hosts': in_groups('unraid'),
        'config_hosts': in_groups('pve', 'pve_standalone', 'pbs', 'unraid'),
        'restore_hosts': in_groups('docker_stacks', 'docker_run', 'amp', 'pve', 'pve_standalone', 'pbs', 'unraid'),
        'setup': pick('base', also=lambda k, e: not e.get('unmanaged')),
        'build': pick('base', 'pve_guest'),
        'amp_vms': pick('amp', 'pve_guest'),
        'amp_hosts': in_groups('amp'),
        'stack_vms': pick('docker_stacks', 'pve_guest'),
        'stack_hosts': pick('docker_stacks'),
        'pve_nodes': pick('pve_node'),
        'image_vms': [k for k, e in hosts.items() if 'pve_guest' in e.get('roles', []) and _vm_view(e).get('vm_name')
                      and 'pbs' in (e.get('backup') or {})],
        'guests': [k for k, e in hosts.items() if not e.get('unmanaged') and {'pve_guest', 'pve_lxc'} & set(e)],
        'hardware_guests': [k for k, e in hosts.items()
                            if not e.get('unmanaged') and {'pve_guest', 'pve_lxc', 'pve_hardware'} & set(e)],
        'user_scripts': [{'name': '%s (%s)' % (name, k), 'value': name} for k, e in hosts.items()
                         for name in (e.get('unraid_host') or {}).get('user_scripts') or {}],
    }


def app_choices(apps, hosts, unraid_containers):
    """The choices of Restore — App, {name: <app> (<its machine>), value: <app>}: every app with a stack or containers. An
    entry without either is only a database (Restore — Database). unraid_containers: {host: [names]}."""
    out = []
    for app, a in sorted(apps.items()):
        if a.get('stack') or a.get('containers'):
            on = [k for k, e in hosts.items() if (a['stack'] in (e.get('docker_stacks') or {}).get('stacks', []) if a.get('stack')
                                                  else set(a['containers']) & set(unraid_containers.get(k) or []))]
            out.append({'name': '%s (%s)' % (app, ', '.join(on)), 'value': app})
    return out


def container_choices(hosts, containers, unraid_containers):
    """The choices that need a container catalog, as {name: <shown>, value: <passed>}, by name:
      stacks             every Compose stack of a machine; the shown text names its containers, so one field answers both
                         "which stack" and "which app". container_definitions gives the containers
      unraid_containers  every container the update job may touch, with its server(s). unraid_containers: {host: [names]}
    """
    stacks = {s for e in hosts.values() for s in (e.get('docker_stacks') or {}).get('stacks', [])}
    parts = {s: sorted(k for k, c in containers.items() if c.get('stack') == s) for s in stacks}
    servers = {}
    for host, names in unraid_containers.items():
        for name in names:
            servers.setdefault(name, []).append(host)
    return {
        'stacks': [{'name': s if parts[s] in ([], [s]) else '%s (%s)' % (s, ', '.join(parts[s])), 'value': s}
                   for s in sorted(stacks)],
        'unraid_containers': [{'name': '%s (%s)' % (n, ', '.join(servers[n])), 'value': n}
                              for n in sorted(servers, key=str.lower)],
    }


def _proxies(entry):
    proxy = entry.get('proxy') or []
    return [proxy] if isinstance(proxy, dict) else proxy


def arr_local_urls(hosts):
    """{'sonarr': 'http://localhost:<port>/sonarr', 'radarr': ...}; an app liberty does not proxy is left out."""
    media = [p for p in _proxies(hosts.get('liberty') or {}) if p.get('subdomain') == 'media']
    ports = {loc['path']: loc['port'] for p in media[:1] for loc in p.get('locations') or [] if 'port' in loc}
    return {app: 'http://localhost:%s/%s' % (ports['^~ /' + app], app)
            for app in ('sonarr', 'radarr') if '^~ /' + app in ports}


def dozzle_agents(definitions, vips):
    out = []
    for key, entry in sorted(definitions.items()):
        dozzle = entry.get('dozzle') or {}
        if dozzle.get('role') != 'agent':
            continue
        upstream = next((p['upstream_ip'] for p in _proxies(entry) if 'upstream_ip' in p), '')
        address = dozzle.get('address') or (vips.get(key) or {}).get('vip') or upstream
        out.append('%s:%s' % (address, DOZZLE_AGENT_PORT))
    return ','.join(out)


def definitions_views(v2, domain_local=None, domain_ext=None):
    """Every view computed from one v2 dict. host_roles and stack_assignments only when both domains are given."""
    hosts = (v2 or {}).get('hosts', {})
    vm = {k: _vm_view(e) for k, e in hosts.items() if 'pve_guest' in e.get('roles', [])}
    host = {k: _host_view(e) for k, e in hosts.items() if 'pve_guest' not in e.get('roles', [])}
    pve = {k: _pve_view(e) for k, e in hosts.items() if 'pve_node' in e.get('roles', [])}
    vip = {k: {f: copy.deepcopy(e['vip'][v]) for f, v in VIP_FIELDS.items() if v in e['vip']}
           for k, e in hosts.items() if 'vip' in e}
    test_offsets = {k: e['vip']['test_offset'] for k, e in hosts.items()
                    if 'vip' in e and 'test_offset' in e['vip']}
    ha = []
    for k, e in hosts.items():
        b = _ha_block(e)
        if b is not None:
            # vmid, name, then the block as written (state + the optional max_relocate, max_restart, failback,
            # auto-rebalance that tasks/pve/pve_ha.yaml passes to pvesh). Host order = HA order (quirk 5).
            ha.append(dict({'vmid': b.get('vmid'), 'name': k}, **b['ha']))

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

    # D2: a host's literal ip by host key, for files that must name another host's address (pve_cluster.yaml: the
    # PBS storage server, the NUT server). Templated ips (vault references, test slots) stay out: they can only be
    # templated in their own plays.
    host_ips = {k: e['ip'] for k, e in hosts.items() if isinstance(e.get('ip'), str) and '{' not in e['ip']}

    out = {
        'vm_definitions': vm, 'host_definitions': host, 'pve_definitions': pve, 'vip_definitions': vip,
        'docker_test_vip_offsets': test_offsets, 'ha_resources': ha, 'pve_pool_exclude_vmids': exclude,
        'stack_roles': stack_roles, 'all_definitions': all_defs, 'host_ips': host_ips, 'form_lists': form_lists(hosts),
        'arr_local_urls': arr_local_urls(host), 'dozzle_remote_agent_env': dozzle_agents(all_defs, vip),
    }
    if domain_local is not None and domain_ext is not None:
        entries = ([(k, v) for k, v in vm.items() if 'vm_vlan_tag' not in v and 'stacks' in v]
                   + [(k, v) for k, v in host.items() if 'stacks' in v])
        roles = {'%s.%s' % (k, domain_local): k for k, _ in entries}
        roles.update({'%s.%s' % (k, domain_ext): k for k, _ in entries})
        out['host_roles'] = roles
        out['stack_assignments'] = {name: stack_roles[k] for name, k in roles.items()}
    return out


class FilterModule:
    """No filters: the scripts and tests import this module. Ansible warns about a file here without this class."""

    def filters(self):
        return {}

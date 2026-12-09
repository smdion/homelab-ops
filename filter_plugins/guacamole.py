"""Guacamole filters: desired connections from the definitions, DB output parsing, retire plan.

Each filter replaces an inline Jinja program in tasks/guacamole/ (named in its
docstring) and returns exactly what that program returned after its
``trim | from_json`` round trip. tests/filter_plugins/ renders the original Jinja
next to each filter on the same inputs and asserts equal results.

Pure Python with no Ansible imports.

A connection is {name, group, protocol, hostname[, port][, username][, password][, command], user_groups}
(the key order of the Jinja it replaced; port is always a string).

Usage (Ansible):
    {{ pve_definitions | guac_ssh_connections(vm_definitions, host_definitions, _semaphore_inv_creds | default({})) }}
"""

import re
from collections.abc import Mapping


def _unique(items):
    """Jinja's ``unique``: first occurrence kept, strings compared case-insensitively."""
    seen, out = [], []
    for item in items:
        key = item.lower() if isinstance(item, str) else item
        if key not in seen:
            seen.append(key)
            out.append(item)
    return out


def _to_int(value):
    """Jinja's ``int`` filter: int(), else int(float()), else 0."""
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return 0


def _attr(obj, key, default):
    """``obj.key | default(default)``: the default when obj is not a mapping or lacks the key."""
    return obj[key] if isinstance(obj, Mapping) and key in obj else default


def _with_guac(definitions):
    """``definitions | dict2items | selectattr('value.guacamole', 'defined')`` as (key, value) pairs."""
    return [(k, v) for k, v in definitions.items() if isinstance(v, Mapping) and 'guacamole' in v]


def _ssh(guac, hostname):
    return {'name': guac['name'], 'group': guac['group'], 'protocol': 'ssh', 'hostname': hostname,
            'user_groups': guac.get('user_groups', [])}


def _with_extras(conn, src, port=''):
    """Add port (``port``, else src's port as a string), password and command when set, then user_groups."""
    if port:
        conn['port'] = port
    elif 'port' in src:
        conn['port'] = str(src['port'])
    for key in ('password', 'command'):
        if key in src:
            conn[key] = src[key]
    conn['user_groups'] = src.get('user_groups', [])
    return conn


# ── tasks/guacamole/sync_guacamole_connections.yaml: desired connections ───────


def guac_ssh_connections(pve_definitions, vm_definitions, host_definitions, inv_creds=None):
    """SSH connections from the definitions (the _pve_json + _vm_json + _host_json programs).

    Every entry with a ``guacamole: {name, group[, protocol][, user_groups]}`` block whose protocol is ssh (the
    default): PVE nodes connect to node_ip, VMs (not on a VLAN: vm_vlan_tag unset) and hosts to vm_hostname.
    Host entries also get username/password from the guacamole block, else from inv_creds[<key>]
    (_semaphore_inv_creds), when non-empty, and command when set.

    Returns the connections in that order: PVE nodes, VMs, hosts.
    """
    out = []
    for _key, d in _with_guac(pve_definitions):
        if d['guacamole'].get('protocol', 'ssh') == 'ssh':
            out.append(_ssh(d['guacamole'], d['node_ip']))
    for _key, d in _with_guac(vm_definitions):
        if 'vm_vlan_tag' not in d and d['guacamole'].get('protocol', 'ssh') == 'ssh':
            out.append(_ssh(d['guacamole'], d['vm_hostname']))
    for key, d in _with_guac(host_definitions):
        guac = d['guacamole']
        if guac.get('protocol', 'ssh') != 'ssh':
            continue
        creds = (inv_creds or {}).get(key, {})
        conn = {'name': guac['name'], 'group': guac['group'], 'protocol': 'ssh', 'hostname': d['vm_hostname'],
                'user_groups': guac.get('user_groups', [])}
        username = guac['username'] if 'username' in guac else creds.get('username', '')
        password = guac['password'] if 'password' in guac else creds.get('password', '')
        if username:
            conn['username'] = username
        if password:
            conn['password'] = password
        if 'command' in guac:
            conn['command'] = guac['command']
        out.append(conn)
    return out


def guac_vnc_connections(vnc_vms, placement, pve_definitions):
    """VNC connections (the _vnc_json program): one per VM placed on a known PVE node.

    vnc_vms   -- _vnc_vms: vm_definitions | dict2items with vnc_display + guacamole
    placement -- the merged /cluster/resources?type=vm data ([{vmid, node, ...}])

    The connection goes to the node's node_ip on port 5900 + vnc_display. VMs that are not running anywhere
    known are skipped.
    """
    out = []
    for entry in vnc_vms:
        vm = entry['value']
        vmid = _to_int(vm['vm_id'])
        nodes = [r['node'] for r in placement if r['vmid'] == vmid]
        node = nodes[0] if nodes else ''
        node_ip = pve_definitions[node]['node_ip'] if node in pve_definitions else ''
        if node_ip:
            guac = vm['guacamole']
            out.append({'name': guac['name'], 'group': guac['group'], 'protocol': 'vnc', 'hostname': node_ip,
                        'port': str(5900 + _to_int(vm['vnc_display'])), 'user_groups': guac.get('user_groups', [])})
    return out


def _internal_port(ports, mapped_port):
    """The container port a 'host:container[/proto]' mapping publishes mapped_port on ('' if none; last wins)."""
    internal = ''
    for pm in ports:
        parts = re.sub('/.*', '', str(pm)).split(':')
        if len(parts) == 2 and parts[0] == mapped_port:
            internal = parts[1]
    return internal


def guac_container_connections(container_definitions, stack_roles, all_definitions, guac_host):
    """Container connections (the _container_json program).

    A container_definitions entry with guacamole + stack runs on the first stack_roles role whose stack list
    holds its stack; the connection goes to that role's vm_hostname (all_definitions). When that host is the
    Guacamole host itself (guac_host), Docker hairpin NAT blocks the mapped port, so the connection uses the
    container name (compose.container_name, else the key with _ -> -) and the container-side port of the
    compose mapping that publishes guacamole.port.
    """
    out = []
    for key, d in container_definitions.items():
        if not isinstance(d, Mapping) or 'guacamole' not in d or 'stack' not in d:
            continue
        role = next((r for r, stacks in stack_roles.items() if d['stack'] in stacks), '')
        if not role or role not in all_definitions:
            continue
        hostname = all_definitions[role].get('vm_hostname', '')
        if not hostname:
            continue
        guac = d['guacamole']
        compose = d.get('compose')
        same_host = hostname == guac_host
        container = _attr(compose, 'container_name', key.replace('_', '-')) if same_host else ''
        mapped_port = str(guac.get('port', ''))
        internal = _internal_port(_attr(compose, 'ports', []), mapped_port) if same_host and mapped_port else ''
        conn = {'name': guac['name'], 'group': guac['group'], 'protocol': guac.get('protocol', 'ssh'),
                'hostname': container if same_host else hostname}
        out.append(_with_extras(conn, guac, internal))
    return out


def guac_extra_connections(extra_connections, host_definitions, vm_definitions):
    """guacamole_extra_connections resolved (the _extra_json program).

    host_ref / vm_ref take the hostname from that definition's vm_hostname; an entry whose ref no longer exists
    is skipped. Other entries use their own hostname.
    """
    out = []
    for item in extra_connections:
        if 'host_ref' in item and item['host_ref'] not in host_definitions:
            continue
        if 'vm_ref' in item and item['vm_ref'] not in vm_definitions:
            continue
        if 'host_ref' in item:
            hostname = host_definitions[item['host_ref']]['vm_hostname']
        elif 'vm_ref' in item:
            hostname = vm_definitions[item['vm_ref']]['vm_hostname']
        else:
            hostname = item['hostname']
        conn = {'name': item['name'], 'group': item['group'], 'protocol': item.get('protocol', 'ssh'),
                'hostname': hostname}
        out.append(_with_extras(conn, item))
    return out


def guac_rewrite_self(connections, guac_host, guac_host_ip):
    """Connections to the Guacamole host itself get its IP (its own FQDN resolves to loopback inside Docker)."""
    return [dict(c, hostname=guac_host_ip) if c['hostname'] == guac_host else c for c in connections]


# ── tasks/guacamole/sync_guacamole_connections.yaml: DB output ─────────────────


def guac_group_ids(lines):
    """psql 'id|name' lines -> {name: id} (the two identical "Parse ... groups" programs)."""
    out = {}
    for line in lines:
        if '|' in line:
            parts = line.split('|')
            out[parts[1]] = _to_int(parts[0])
    return out


def guac_current_connections(lines):
    """psql 'id|name|protocol|group' lines -> {name: {id, protocol, group}} ("Parse current connections")."""
    out = {}
    for line in lines:
        if '|' in line:
            parts = line.split('|')
            out[parts[1]] = {'id': _to_int(parts[0]), 'protocol': parts[2], 'group': parts[3]}
    return out


def guac_group_user_groups(connections, admin_groups):
    """{connection group: [user groups that need READ on it]} ("Build connection group to user group mapping").

    Each connection adds its user_groups plus admin_groups to its group's list (unique, first seen first).
    """
    out = {}
    for conn in connections:
        groups = _unique(conn.get('user_groups', []) + admin_groups)
        if groups:
            out[conn['group']] = _unique(out.get(conn['group'], []) + groups)
    return out


# ── tasks/guacamole/guacamole_retire.yaml ───────────────────────────────────────


def guac_retire_plan(definition, key, extra_connections, sources, admin_groups):
    """What a retired guest's Guacamole cleanup removes (task "Work out the guest's connections and user groups").

    definition        -- _gr_def, the retired guest's definition (its own guacamole block, if any)
    key               -- _gr_key, its definition key
    extra_connections -- guacamole_extra_connections (entries whose host_ref / vm_ref is key belong to it)
    sources           -- [pve, vm, host, container definitions]: every other entry's user_groups stay in use
    admin_groups      -- guacamole_admin_groups (never removed)

    Returns {conns: [{name, group, source}], extras: [extra entry names], remove: [user groups only these
    connections used], keep: [the guest's other user groups]}. remove/keep are in first-seen order (the
    Jinja's ``difference`` returned them in set order).
    """
    own = _attr(definition, 'guacamole', {})
    conns, mine, extras, used = [], [], [], []
    if isinstance(own, Mapping) and 'name' in own:
        conns.append({'name': own['name'], 'group': own.get('group', ''), 'source': 'definition'})
        mine += own.get('user_groups', [])
    for c in extra_connections:
        if c.get('host_ref', '') == key or c.get('vm_ref', '') == key:
            extras.append(c['name'])
            conns.append({'name': c['name'], 'group': c.get('group', ''), 'source': 'guacamole.yaml extra entry'})
            mine += c.get('user_groups', [])
        else:
            used += c.get('user_groups', [])
    for src in sources:
        for k, d in src.items():
            if k != key and isinstance(d, Mapping) and 'guacamole' in d:
                used += _attr(d['guacamole'], 'user_groups', [])
    mine = _unique(mine)
    remove = [g for g in mine if g not in used and g not in admin_groups]
    return {'conns': conns, 'extras': extras, 'remove': remove, 'keep': [g for g in mine if g not in remove]}


class FilterModule(object):
    def filters(self):
        return {
            'guac_ssh_connections': guac_ssh_connections,
            'guac_vnc_connections': guac_vnc_connections,
            'guac_container_connections': guac_container_connections,
            'guac_extra_connections': guac_extra_connections,
            'guac_rewrite_self': guac_rewrite_self,
            'guac_group_ids': guac_group_ids,
            'guac_current_connections': guac_current_connections,
            'guac_group_user_groups': guac_group_user_groups,
            'guac_retire_plan': guac_retire_plan,
        }

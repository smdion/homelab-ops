"""Guacamole filters: desired connections from the definitions, DB output parsing, the sync's SQL, retire plan.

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
    container name (container_name, else service_name, else the key with _ -> -) and the container-side port of the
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
        service = _attr(compose, 'service_name', key.replace('_', '-'))
        container = _attr(compose, 'container_name', service) if same_host else ''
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
    """psql 'id|name|protocol|group' lines -> [{id, name, protocol, group}] ("Parse current connections")."""
    rows = [line.split('|') for line in lines if '|' in line]
    return [{'id': _to_int(r[0]), 'name': r[1], 'protocol': r[2], 'group': r[3]} for r in rows]


def guac_orphans(rows, connections):
    """The connections in the database ([{name, group, ...}]) that no definition produces.

    A connection is its group plus its name: "Sentinel" in PiKVM and "Sentinel" in SSH are two.
    """
    desired = {(c['group'], c['name']) for c in connections}
    return [r for r in rows if (r['group'], r['name']) not in desired]


def guac_connection_changes(connections, current):
    """What the sync is about to do, for the alert: "new in PiKVM: A, B; moved to SSH: C", or '' when it moves and adds none.

    connections -- _desired_connections; current -- guac_current_connections. A changed parameter is not named here:
    the passwords and keys among them never leave the database.
    """
    there = {(c['group'], c['name']) for c in current}
    movable = {c['name'] for c in guac_orphans(current, connections)}   # as guac_connections_sql finds them
    new, moved = {}, {}
    for c in connections:
        if (c['group'], c['name']) not in there:
            (moved if c['name'] in movable else new).setdefault(c['group'], []).append(c['name'])
    return '; '.join('%s %s: %s' % (what, group, ', '.join(sorted(names)))
                     for what, found in (('new in', new), ('moved to', moved)) for group, names in sorted(found.items()))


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


# ── tasks/guacamole/sync_guacamole_connections.yaml: the SQL it runs ───────────
#
# These replace the two SQL heredocs the sync ran once per connection ("Create or update connections" and
# "Converge user group permissions per connection"). They return one script for all connections, run by one psql
# call with ON_ERROR_STOP. Every value is a quoted SQL literal (the old Jinja escaped only the private key, so a quote
# in a password or name broke the statement) and every group id is an integer.


def _lit(value):
    """A SQL string literal: single-quoted, quotes doubled. Refuses '$$', which would end the DO body early."""
    text = str(value)
    if '$$' in text:
        raise ValueError("a Guacamole value contains '$$', which cannot go inside a DO $$ block")
    return "'" + text.replace("'", "''") + "'"


def _group_id(group_ids, group):
    if group not in group_ids:
        raise ValueError(f"connection group {group!r} has no id (it was not created)")
    return str(int(group_ids[group]))


def _param(name, value):
    return ('INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)\n'
            f'VALUES (conn_id, {_lit(name)}, {_lit(value)});')


def _connection_params(conn, ssh_defaults):
    """The parameter rows of one connection, in the order the old Jinja inserted them."""
    protocol = conn['protocol']
    rows = [('hostname', conn['hostname']),
            ('port', conn.get('port', '22' if protocol == 'ssh' else '5900'))]
    if protocol == 'ssh':
        rows.append(('username', conn.get('username', ssh_defaults['username'])))
        if conn.get('password'):
            rows.append(('password', conn['password']))
        else:
            rows.append(('private-key', ssh_defaults['private_key']))
        rows.append(('enable-sftp', str(ssh_defaults['enable_sftp']).lower()))
        rows.append(('sftp-root-directory', ssh_defaults['sftp_root_directory']))
        if conn.get('command'):
            rows.append(('command', conn['command']))
    if protocol == 'vnc' and conn.get('password'):
        rows.append(('password', conn['password']))
    rows += list(conn.get('parameters', {}).items())    # any other Guacamole parameter, by its own name
    return rows


def guac_connections_sql(connections, group_ids, ssh_defaults):
    """SQL that creates or updates every desired connection and rewrites its parameters.

    connections  -- _desired_connections
    group_ids    -- _group_ids ({group name: id}, after the missing groups were created)
    ssh_defaults -- guacamole_ssh_defaults (username, private_key, enable_sftp, sftp_root_directory)

    Per connection: find it by name in its group, else in a group where no desired connection has that name (it moved);
    set its group and protocol, or create it; then delete its parameters and insert the desired ones.
    """
    blocks = []
    for conn in connections:
        name, gid, protocol = _lit(conn['name']), _group_id(group_ids, conn['group']), _lit(conn['protocol'])
        taken = sorted({int(_group_id(group_ids, c['group'])) for c in connections if c['name'] == conn['name']} - {int(gid)})
        not_taken = f"\n    AND (parent_id IS NULL OR parent_id NOT IN ({', '.join(map(str, taken))}))" if taken else ''
        params = '\n\n'.join(_param(k, v) for k, v in _connection_params(conn, ssh_defaults))
        blocks.append(f"""DO $$
DECLARE
  conn_id INTEGER;
BEGIN
  SELECT connection_id INTO conn_id
  FROM guacamole_connection
  WHERE connection_name = {name}{not_taken}
  ORDER BY (parent_id = {gid}) DESC NULLS LAST, connection_id
  LIMIT 1;

  IF conn_id IS NOT NULL THEN
    UPDATE guacamole_connection
    SET parent_id = {gid}, protocol = {protocol}
    WHERE connection_id = conn_id;
  ELSE
    INSERT INTO guacamole_connection (connection_name, parent_id, protocol)
    VALUES ({name}, {gid}, {protocol});

    SELECT connection_id INTO conn_id
    FROM guacamole_connection
    WHERE connection_name = {name}
      AND parent_id = {gid};
  END IF;

  DELETE FROM guacamole_connection_parameter WHERE connection_id = conn_id;

{params}

END $$;
""")
    return '\n'.join(blocks)


def guac_permissions_sql(connections, group_ids, admin_groups):
    """SQL that sets each connection's user-group READ permissions to exactly its user_groups plus admin_groups.

    Stale USER_GROUP READ grants are removed and the declared ones added; grants to single users (type USER) are
    never touched. A connection that is not in its group logs a NOTICE and is skipped.
    """
    blocks = []
    for conn in connections:
        name, gid = _lit(conn['name']), _group_id(group_ids, conn['group'])
        declared = _unique(list(conn.get('user_groups', [])) + list(admin_groups))
        if declared:
            names = ','.join(_lit(g) for g in declared)
            body = f"""  DELETE FROM guacamole_connection_permission
  WHERE connection_id = conn_id AND permission = 'READ'
    AND entity_id IN (
      SELECT entity_id FROM guacamole_entity WHERE type = 'USER_GROUP'
    )
    AND entity_id NOT IN (
      SELECT entity_id FROM guacamole_entity
      WHERE type = 'USER_GROUP'
        AND name IN ({names})
    );

  INSERT INTO guacamole_connection_permission (entity_id, connection_id, permission)
  SELECT e.entity_id, conn_id, 'READ'
  FROM guacamole_entity e
  WHERE e.type = 'USER_GROUP'
    AND e.name IN ({names})
  ON CONFLICT DO NOTHING;"""
        else:
            body = """  DELETE FROM guacamole_connection_permission
  WHERE connection_id = conn_id AND permission = 'READ'
    AND entity_id IN (
      SELECT entity_id FROM guacamole_entity WHERE type = 'USER_GROUP'
    );"""
        notice = _lit('Connection not found: ' + str(conn['name']).replace('%', '%%'))
        blocks.append(f"""DO $$
DECLARE
  conn_id INTEGER;
BEGIN
  SELECT connection_id INTO conn_id
  FROM guacamole_connection
  WHERE connection_name = {name}
    AND parent_id = {gid};

  IF conn_id IS NULL THEN
    RAISE NOTICE {notice};
    RETURN;
  END IF;

{body}
END $$;
""")
    return '\n'.join(blocks)


def guac_groups_sql(names):
    """SQL that creates these connection groups at the top level (the sync passes only the missing ones)."""
    return '\n'.join('INSERT INTO guacamole_connection_group (connection_group_name, type)\n'
                     f"VALUES ({_lit(n)}, 'ORGANIZATIONAL') ON CONFLICT DO NOTHING;" for n in names)


def guac_delete_group_sql(name):
    """SQL that deletes a top-level connection group, only while it is empty (a group takes its connections with it)."""
    return ('DELETE FROM guacamole_connection_group g\n'
            f'WHERE g.parent_id IS NULL AND g.connection_group_name = {_lit(name)}\n'
            '  AND NOT EXISTS (SELECT 1 FROM guacamole_connection c WHERE c.parent_id = g.connection_group_id)\n'
            '  AND NOT EXISTS (SELECT 1 FROM guacamole_connection_group s WHERE s.parent_id = g.connection_group_id);')


def guac_user_groups_sql(names):
    """SQL that makes sure each user group exists (its entity and its user_group row)."""
    return '\n'.join(f"""INSERT INTO guacamole_entity (name, type)
VALUES ({_lit(n)}, 'USER_GROUP') ON CONFLICT (type, name) DO NOTHING;
INSERT INTO guacamole_user_group (entity_id)
SELECT entity_id FROM guacamole_entity WHERE name = {_lit(n)} AND type = 'USER_GROUP'
ON CONFLICT (entity_id) DO NOTHING;""" for n in names)


def guac_group_permissions_sql(group_user_groups, group_ids):
    """SQL that grants READ on each connection group to its user groups ({connection group: [user groups]})."""
    return '\n'.join(f"""INSERT INTO guacamole_connection_group_permission (entity_id, connection_group_id, permission)
SELECT e.entity_id, {_group_id(group_ids, group)}, 'READ' FROM guacamole_entity e
WHERE e.type = 'USER_GROUP' AND e.name IN ({','.join(_lit(u) for u in users)})
ON CONFLICT DO NOTHING;""" for group, users in group_user_groups.items() if users)


# The scripts above rewrite rows that are already right, so "a statement ran" says nothing. A checksum of every table
# they write, taken before and after in the same psql run, tells whether anything is different now.
_STATE_TABLES = ['guacamole_connection', 'guacamole_connection_parameter', 'guacamole_connection_permission',
                 'guacamole_connection_group', 'guacamole_connection_group_permission', 'guacamole_entity',
                 'guacamole_user_group']
_STATE_SQL = ("SELECT 'state:' || md5(concat_ws('|', "
              + ', '.join(f"'{t}', (SELECT string_agg(t::text, ',' ORDER BY t::text) FROM {t} t)"
                          for t in _STATE_TABLES) + '));')


def guac_report_change(sql):
    """The script with the checksum before and after it; guac_changed reads the two from psql's output."""
    return f'{_STATE_SQL}\n{sql}\n{_STATE_SQL}\n'


def guac_changed(stdout):
    """Whether a guac_report_change script changed anything. Output without both checksums counts as changed."""
    states = re.findall(r'\bstate:([0-9a-f]{32})\b', stdout or '')
    return len(states) != 2 or states[0] != states[1]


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
            'guac_orphans': guac_orphans,
            'guac_connection_changes': guac_connection_changes,
            'guac_group_user_groups': guac_group_user_groups,
            'guac_connections_sql': guac_connections_sql,
            'guac_permissions_sql': guac_permissions_sql,
            'guac_groups_sql': guac_groups_sql,
            'guac_delete_group_sql': guac_delete_group_sql,
            'guac_user_groups_sql': guac_user_groups_sql,
            'guac_group_permissions_sql': guac_group_permissions_sql,
            'guac_report_change': guac_report_change,
            'guac_changed': guac_changed,
            'guac_retire_plan': guac_retire_plan,
        }

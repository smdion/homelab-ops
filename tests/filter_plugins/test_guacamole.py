"""filter_plugins/guacamole.py: equivalence with the original Jinja (tasks/guacamole/sync_guacamole_connections.yaml,
tasks/guacamole/guacamole_retire.yaml) and direct unit tests.

The sync programs were task ``vars:`` (whitespace-padded JSON strings) combined by the task's own expression, so
the equivalence test renders the ORIGINAL task as Ansible would: its vars as lazy templates and its set_fact
expression on top. That is compared with the CURRENT call site (read from the YAML) and with direct filter calls.
"""

import copy
import json

import guacamole
import original_jinja as orig
import pytest
import yaml
from conftest import ROOT, as_data, call_site, render

SYNC = 'tasks/guacamole/sync_guacamole_connections.yaml'
GUAC_HOST = 'apps.lan'

PVE_DEFINITIONS = {
    'pve1': {'node_ip': '10.0.0.11', 'guacamole': {'name': 'PVE1', 'group': 'Proxmox'}},
    'pve2': {'node_ip': '10.0.0.12', 'guacamole': {'name': 'PVE2', 'group': 'Proxmox', 'user_groups': ['Ops']}},
    'sentinel': {'node_ip': '10.0.0.13', 'guacamole': {'name': 'Sentinel', 'group': 'Proxmox', 'protocol': 'rdp'}},
    'pve3': {'node_ip': '10.0.0.14'},
}
VM_DEFINITIONS = {
    'core': {'vm_id': 400, 'vm_hostname': 'core.lan', 'guacamole': {'name': 'Core', 'group': 'Docker'}},
    'apps': {'vm_id': 401, 'vm_hostname': 'apps.lan', 'guacamole': {'name': 'Apps', 'group': 'Docker',
                                                                   'user_groups': ['Guac-Apps', 'ops']}},
    'amp': {'vm_id': 700, 'vm_hostname': 'amp.lan',
            'guacamole': {'name': 'AMP', 'group': 'Game Server', 'command': 'sudo su -l amp'}},
    'desktop': {'vm_id': '500', 'vm_hostname': 'desktop.lan', 'vnc_display': 1,
                'guacamole': {'name': 'Desktop', 'group': 'Hosted Desktops', 'protocol': 'vnc'}},
    'sandbox': {'vm_id': 900, 'vm_hostname': 'sandbox.lan', 'vnc_display': '2', 'pve_target_node': 'sentinel',
                'guacamole': {'name': 'Sandbox', 'group': 'Hosted Desktops', 'protocol': 'vnc',
                              'user_groups': ['Guac-Sandbox']}},
    'offline': {'vm_id': 901, 'vm_hostname': 'offline.lan', 'vnc_display': 3,
                'guacamole': {'name': 'Offline', 'group': 'Hosted Desktops', 'protocol': 'vnc'}},
    'testvm': {'vm_id': 950, 'vm_hostname': 'testvm.lan', 'vm_vlan_tag': 30,
               'guacamole': {'name': 'Test', 'group': 'Test'}},
    'plain': {'vm_id': 402, 'vm_hostname': 'plain.lan'},
}
HOST_DEFINITIONS = {
    'vps': {'vm_hostname': 'vps.remote', 'guacamole': {'name': 'VPS', 'group': 'Docker'}},
    'nas': {'vm_hostname': 'nas.lan', 'guacamole': {'name': 'NAS', 'group': 'NAS', 'username': 'admin',
                                                    'command': 'bash'}},
    'unraid': {'vm_hostname': 'unraid.lan', 'guacamole': {'name': 'unRAID', 'group': 'unRAID', 'password': ''}},
    'pikvm': {'vm_hostname': 'pikvm.lan', 'guacamole': {'name': 'PiKVM', 'group': 'Appliances', 'protocol': 'ssh',
                                                        'user_groups': ['Ops']}},
    'switch': {'vm_hostname': 'switch.lan', 'guacamole': {'name': 'Switch', 'group': 'Net', 'protocol': 'telnet'}},
    'pdm': {'vm_hostname': 'pdm.lan'},
}
INV_CREDS = {'unraid': {'username': 'root', 'password': 'from-inventory'}, 'pikvm': {'username': ''},
             'vps': {}}
CONTAINER_DEFINITIONS = {
    'code_server': {'stack': 'dev_tools', 'compose': {'ports': ['8443:8443']},
                    'guacamole': {'name': 'Code', 'group': 'Apps', 'protocol': 'http', 'port': 8443}},
    'guac_desktop': {'stack': 'apps_stack', 'compose': {'container_name': 'webtop', 'ports': ['3390:3388', '3390:3389/tcp', '3000:3000', 3001]},
                     'guacamole': {'name': 'Webtop', 'group': 'Apps', 'protocol': 'rdp', 'port': 3390,
                                   'password': 'pw', 'user_groups': ['Guac-Apps']}},
    'term_box': {'stack': 'apps_stack', 'compose': {},
                 'guacamole': {'name': 'Term', 'group': 'Apps', 'port': 2222, 'command': 'sh'}},
    'no_port_map': {'stack': 'apps_stack',
                    'guacamole': {'name': 'NoMap', 'group': 'Apps', 'protocol': 'vnc', 'port': '5901'}},
    'orphan': {'stack': 'nowhere', 'guacamole': {'name': 'Orphan', 'group': 'Apps'}},
    'no_host': {'stack': 'hostless', 'guacamole': {'name': 'NoHost', 'group': 'Apps'}},
    'nostack': {'guacamole': {'name': 'NoStack', 'group': 'Apps'}},
    'plain': {'stack': 'apps_stack'},
}
STACK_ROLES = {'core': ['infra'], 'apps': ['apps_stack', 'media'], 'dev': ['dev_tools'], 'ghost': ['hostless']}
ALL_DEFINITIONS = {'core': {'vm_hostname': 'core.lan'}, 'apps': {'vm_hostname': GUAC_HOST},
                   'dev': {'vm_hostname': 'dev.lan'}, 'ghost': {'vm_hostname': ''}}
EXTRA = [
    {'name': 'Red-5', 'protocol': 'vnc', 'hostname': '10.0.0.50', 'group': 'Hosted Desktops', 'port': 5900,
     'password': 'secret'},
    {'name': 'Core root', 'host_ref': 'vps', 'group': 'Docker', 'command': 'sudo -i', 'user_groups': ['Ops']},
    {'name': 'Apps DB', 'vm_ref': 'apps', 'group': 'Docker'},
    {'name': 'Retired', 'vm_ref': 'gone', 'group': 'Docker'},
    {'name': 'Retired host', 'host_ref': 'gone', 'group': 'Docker'},
]
PLACEMENT = [{'vmid': 500, 'node': 'pve2', 'status': 'running'}, {'vmid': 900, 'node': 'sentinel'},
             {'vmid': 901, 'node': 'pve9'}, {'vmid': 400, 'node': 'pve1'}]


def _vnc_vms(vm_definitions):
    return [{'key': k, 'value': v} for k, v in vm_definitions.items()
            if 'vnc_display' in v and 'guacamole' in v]


def _sync_vars(**overrides):
    out = {'pve_definitions': PVE_DEFINITIONS, 'vm_definitions': VM_DEFINITIONS, 'host_definitions': HOST_DEFINITIONS,
           'container_definitions': CONTAINER_DEFINITIONS, 'stack_roles': STACK_ROLES,
           'all_definitions': ALL_DEFINITIONS, 'guacamole_extra_connections': EXTRA, '_guac_host': GUAC_HOST,
           '_semaphore_inv_creds': INV_CREDS, '_cluster_vms': {'json': {'data': PLACEMENT}}}
    out.update(overrides)
    if '_vnc_vms' not in out:
        out['_vnc_vms'] = _vnc_vms(out['vm_definitions'])
    return {k: v for k, v in out.items() if v is not None}


ORIGINAL_DESIRED_VARS = {'_pve_json': orig.GUAC_PVE, '_vm_json': orig.GUAC_VM, '_host_json': orig.GUAC_HOST,
                         '_ssh_connections': orig.GUAC_SSH, '_vnc_json': orig.GUAC_VNC,
                         '_container_json': orig.GUAC_CONTAINER, '_extra_json': orig.GUAC_EXTRA}


def _desired_by_filters(v):
    return (guacamole.guac_ssh_connections(v['pve_definitions'], v['vm_definitions'], v['host_definitions'],
                                           v.get('_semaphore_inv_creds', {}))
            + guacamole.guac_vnc_connections(v['_vnc_vms'], v.get('_cluster_vms', {}).get('json', {}).get('data', []),
                                             v['pve_definitions'])
            + guacamole.guac_container_connections(v['container_definitions'], v['stack_roles'],
                                                   v['all_definitions'], v['_guac_host'])
            + guacamole.guac_extra_connections(v['guacamole_extra_connections'], v['host_definitions'],
                                               v['vm_definitions']))


DESIRED_CASES = {
    'typical': {},
    'no-inventory-creds': {'_semaphore_inv_creds': None},
    'no-vnc-vms-no-placement': {'_vnc_vms': [], '_cluster_vms': None},
    'guac-host-elsewhere': {'_guac_host': 'other.lan'},
    'empty': {'pve_definitions': {}, 'vm_definitions': {}, 'host_definitions': {}, 'container_definitions': {},
              'guacamole_extra_connections': [], '_vnc_vms': [], '_cluster_vms': None},
}


@pytest.mark.parametrize('case', sorted(DESIRED_CASES))
def test_desired_connections_match_original(case):
    variables = _sync_vars(**DESIRED_CASES[case])
    want = as_data(render(orig.GUAC_DESIRED, variables, templates=ORIGINAL_DESIRED_VARS))
    current = render(call_site(SYNC, '_desired_connections', 'guac_ssh_connections'), variables)
    assert as_data(current) == want
    assert as_data(_desired_by_filters(variables)) == want


@pytest.mark.parametrize('case', sorted(DESIRED_CASES))
def test_each_connection_source_matches_original(case):
    """Each original vars: program on its own against the filter that replaced it."""
    v = _sync_vars(**DESIRED_CASES[case])

    def original(name):
        return as_data(render('{{ %s }}' % name, v, templates=ORIGINAL_DESIRED_VARS))

    assert original('_ssh_connections') == as_data(guacamole.guac_ssh_connections(
        v['pve_definitions'], v['vm_definitions'], v['host_definitions'], v.get('_semaphore_inv_creds', {})))
    assert original('_vnc_json') == as_data(guacamole.guac_vnc_connections(
        v['_vnc_vms'], v.get('_cluster_vms', {}).get('json', {}).get('data', []), v['pve_definitions']))
    assert original('_container_json') == as_data(guacamole.guac_container_connections(
        v['container_definitions'], v['stack_roles'], v['all_definitions'], v['_guac_host']))
    assert original('_extra_json') == as_data(guacamole.guac_extra_connections(
        v['guacamole_extra_connections'], v['host_definitions'], v['vm_definitions']))


@pytest.mark.parametrize('guac_ip', ['10.0.0.40', ''])
def test_rewrite_self_matches_original(guac_ip):
    desired = _desired_by_filters(_sync_vars())
    variables = {'_desired_connections': desired, '_guac_host': GUAC_HOST, '_guac_host_ip': guac_ip}
    want = as_data(render('{{ _rewritten | trim | from_json }}', variables, templates={'_rewritten': orig.GUAC_REWRITE}))
    assert as_data(render(call_site(SYNC, '_desired_connections', 'guac_rewrite_self'), variables)) == want
    assert as_data(guacamole.guac_rewrite_self(desired, GUAC_HOST, guac_ip)) == want


def _real_sync_vars(repo_vars):
    """The repo's own definitions and guacamole.yaml (stack_roles/all_definitions are Jinja there: built here)."""
    vm, hosts, containers = repo_vars['vm_definitions'], repo_vars['host_definitions'], repo_vars['container_definitions']
    stack_roles = {role: d['stacks'] for role, d in vm.items() if isinstance(d, dict) and 'stacks' in d}
    all_definitions = dict(vm, **hosts)
    return _sync_vars(pve_definitions=repo_vars['pve_definitions'], vm_definitions=vm, host_definitions=hosts,
                      container_definitions=containers, stack_roles=stack_roles, all_definitions=all_definitions,
                      guacamole_extra_connections=repo_vars['guacamole_extra_connections'],
                      _guac_host=all_definitions.get('apps', {}).get('vm_hostname', ''),
                      _semaphore_inv_creds={}, _cluster_vms={'json': {'data': [
                          {'vmid': int(d['vm_id']), 'node': next(iter(repo_vars['pve_definitions']))}
                          for d in vm.values()
                          if isinstance(d, dict) and 'vnc_display' in d and str(d['vm_id']).isdigit()]}})


def test_desired_connections_real_definitions(repo_vars):
    variables = _real_sync_vars(repo_vars)
    want = as_data(render(orig.GUAC_DESIRED, variables, templates=ORIGINAL_DESIRED_VARS))
    assert as_data(render(call_site(SYNC, '_desired_connections', 'guac_ssh_connections'), variables)) == want
    assert as_data(_desired_by_filters(variables)) == want
    assert len(want) > 10


def test_desired_connections_unit():
    got = {c['name']: c for c in _desired_by_filters(_sync_vars())}
    assert got['PVE2'] == {'name': 'PVE2', 'group': 'Proxmox', 'protocol': 'ssh', 'hostname': '10.0.0.12',
                           'user_groups': ['Ops']}
    assert 'Sentinel' not in got and 'Test' not in got and 'Switch' not in got
    assert got['NAS'] == {'name': 'NAS', 'group': 'NAS', 'protocol': 'ssh', 'hostname': 'nas.lan', 'username': 'admin',
                          'command': 'bash', 'user_groups': []}
    # an empty guacamole password still wins over the inventory one (default() only fires on undefined)
    assert got['unRAID'] == {'name': 'unRAID', 'group': 'unRAID', 'protocol': 'ssh', 'hostname': 'unraid.lan',
                             'username': 'root', 'user_groups': []}
    assert got['Desktop']['hostname'] == '10.0.0.12' and got['Desktop']['port'] == '5901'
    assert got['Sandbox']['hostname'] == '10.0.0.13' and got['Sandbox']['port'] == '5902'
    assert 'Offline' not in got
    assert got['Code'] == {'name': 'Code', 'group': 'Apps', 'protocol': 'http', 'hostname': 'dev.lan', 'port': '8443',
                           'user_groups': []}
    assert got['Webtop'] == {'name': 'Webtop', 'group': 'Apps', 'protocol': 'rdp', 'hostname': 'webtop',
                             'port': '3389', 'password': 'pw', 'user_groups': ['Guac-Apps']}
    assert got['Term'] == {'name': 'Term', 'group': 'Apps', 'protocol': 'ssh', 'hostname': 'term-box', 'port': '2222',
                           'command': 'sh', 'user_groups': []}
    assert got['NoMap']['hostname'] == 'no-port-map' and got['NoMap']['port'] == '5901'
    assert not {'Orphan', 'NoHost', 'NoStack', 'Retired', 'Retired host'} & set(got)
    assert got['Red-5']['port'] == '5900' and got['Red-5']['hostname'] == '10.0.0.50'
    assert got['Core root']['hostname'] == 'vps.remote' and got['Apps DB']['hostname'] == 'apps.lan'
    assert list(got['Red-5']) == ['name', 'group', 'protocol', 'hostname', 'port', 'password', 'user_groups']


# ── DB output parsing ───────────────────────────────────────────────────────────

GROUP_LINES = ['3|Docker', '7|Hosted Desktops', 'garbage', '', '12|Proxmox', 'x|Broken', '9|Docker']
CONNECTION_LINES = ['14|Core|ssh|Docker', '15|Desktop|vnc|Hosted Desktops', '16|Loose|ssh|', 'no separator']


@pytest.mark.parametrize('lines', [GROUP_LINES, [], None])
def test_group_ids_match_original(lines):
    raw = {} if lines is None else {'stdout_lines': lines}
    variables = {'_current_groups_raw': raw}
    want = as_data(render('{{ _parsed | trim | from_json }}', variables,
                          templates={'_parsed': orig.GUAC_CURRENT_GROUPS}))
    assert as_data(render(call_site(SYNC, '_current_groups', 'guac_group_ids'), variables)) == want
    assert as_data(guacamole.guac_group_ids(lines or [])) == want


@pytest.mark.parametrize('refreshed', [None, {'skipped': True}, {'stdout_lines': ['1|New', '3|Docker']}])
@pytest.mark.parametrize('current', [None, {'stdout_lines': GROUP_LINES}])
def test_group_id_map_matches_original(refreshed, current):
    variables = {k: v for k, v in (('_refreshed_groups_raw', refreshed), ('_current_groups_raw', current)) if v}
    want = as_data(render('{{ _parsed | trim | from_json }}', variables, templates={'_parsed': orig.GUAC_GROUP_IDS}))
    assert as_data(render(call_site(SYNC, '_group_ids', 'guac_group_ids'), variables)) == want


@pytest.mark.parametrize('lines', [CONNECTION_LINES, []])
def test_current_connections_match_original(lines):
    variables = {'_current_connections_raw': {'stdout_lines': lines}}
    want = as_data(render('{{ _parsed | trim | from_json }}', variables,
                          templates={'_parsed': orig.GUAC_CURRENT_CONNECTIONS}))
    assert as_data(render(call_site(SYNC, '_current_connections', 'guac_current_connections'), variables)) == want
    assert as_data(guacamole.guac_current_connections(lines)) == want


@pytest.mark.parametrize('admins', [['Admins'], [], ['admins', 'Ops']])
def test_group_user_groups_match_original(admins):
    desired = _desired_by_filters(_sync_vars())
    variables = {'_desired_connections': desired, 'guacamole_admin_groups': admins}
    want = as_data(render('{{ _parsed | trim | from_json }}', variables,
                          templates={'_parsed': orig.GUAC_GROUP_USER_GROUPS}))
    assert as_data(render(call_site(SYNC, '_group_user_groups', 'guac_group_user_groups'), variables)) == want
    assert as_data(guacamole.guac_group_user_groups(desired, admins)) == want


def test_parsing_unit():
    assert guacamole.guac_group_ids(GROUP_LINES) == {'Docker': 9, 'Hosted Desktops': 7, 'Proxmox': 12, 'Broken': 0}
    assert guacamole.guac_current_connections(CONNECTION_LINES)['Loose'] == {'id': 16, 'protocol': 'ssh', 'group': ''}
    got = guacamole.guac_group_user_groups(
        [{'group': 'A', 'user_groups': ['x', 'X']}, {'group': 'A', 'user_groups': ['y']}, {'group': 'B'}], [])
    assert got == {'A': ['x', 'y']}


# ── guac_connections_sql / guac_permissions_sql ────────────────────────────────
#
# The original ran one psql heredoc per connection; the filters return one script for all of them. On inputs without
# quotes the statements must be the same: both are compared line by line with comments, blank lines and the
# docker exec / ENDSQL wrapper dropped.

SSH_DEFAULTS = {'username': 'ansible', 'private_key': '-----BEGIN KEY-----\nAAAA\n-----END KEY-----',
                'enable_sftp': True, 'sftp_root_directory': '/home/ansible'}


def _statements(sql):
    lines = [line.strip() for line in sql.splitlines()]
    return [line for line in lines
            if line and not line.startswith('--') and not line.startswith('docker exec') and line != 'ENDSQL']


def _group_ids_for(desired):
    return {g: i for i, g in enumerate(sorted({c['group'] for c in desired}), start=3)}


def _original_sql(template, desired, group_ids, admins):
    variables = {'_guac_container': 'guacamole-db', '_guac_db_user': 'guac', '_guac_db_name': 'guac',
                 '_group_ids': group_ids, 'guacamole_ssh_defaults': SSH_DEFAULTS, 'guacamole_admin_groups': admins,
                 '_ssh_private_key_sql': SSH_DEFAULTS['private_key'].replace("'", "''")}
    out = []
    for item in desired:
        out += _statements(render(template, dict(variables, item=item)))
    return out


def _sql_cases(repo_vars):
    synthetic = _desired_by_filters(_sync_vars())
    # Vault references stay unrendered strings here ("{{ vault_x | default('') }}"); their quotes are dropped, since
    # the original could not write a quote at all
    real = json.loads(json.dumps(_desired_by_filters(_real_sync_vars(repo_vars))).replace("'", ''))
    return {'synthetic': synthetic, 'real-definitions': real}


@pytest.mark.parametrize('case', ['synthetic', 'real-definitions'])
@pytest.mark.parametrize('admins', [['Admins'], [], ['admins', 'Ops']])
def test_connections_sql_matches_original(repo_vars, case, admins):
    desired = _sql_cases(repo_vars)[case]
    assert len(desired) > 5
    group_ids = _group_ids_for(desired)
    want = _original_sql(orig.GUAC_CONNECTION_SQL, desired, group_ids, admins)
    assert _statements(guacamole.guac_connections_sql(desired, group_ids, SSH_DEFAULTS)) == want
    want = _original_sql(orig.GUAC_PERMISSION_SQL, desired, group_ids, admins)
    assert _statements(guacamole.guac_permissions_sql(desired, group_ids, admins)) == want


def test_sql_call_sites_use_the_filters():
    """The task feeds exactly these filters to psql on stdin, with ON_ERROR_STOP."""
    variables = {'_desired_connections': _desired_by_filters(_sync_vars()), 'guacamole_ssh_defaults': SSH_DEFAULTS,
                 'guacamole_admin_groups': ['Admins']}
    variables['_group_ids'] = _group_ids_for(variables['_desired_connections'])
    conns = render(call_site(SYNC, 'stdin', 'guac_connections_sql'), variables)
    perms = render(call_site(SYNC, 'stdin', 'guac_permissions_sql'), variables)
    assert conns.strip() == guacamole.guac_report_change(guacamole.guac_connections_sql(
        variables['_desired_connections'], variables['_group_ids'], SSH_DEFAULTS)).strip()
    assert perms.strip() == guacamole.guac_report_change(guacamole.guac_permissions_sql(
        variables['_desired_connections'], variables['_group_ids'], ['Admins'])).strip()
    tasks = yaml.safe_load((ROOT / SYNC).read_text())
    writers = [t for t in tasks if 'stdin' in (t.get('ansible.builtin.command') or {})]
    assert len(writers) == 5
    for t in writers:
        argv = t['ansible.builtin.command']['argv']
        assert 'ON_ERROR_STOP=1' in argv and argv[:3] == ['docker', 'exec', '-i']
        if t['name'] != 'Create missing connection groups':      # runs only when one is missing
            assert '| guac_report_change' in t['ansible.builtin.command']['stdin']
            assert t['changed_when'] == t['register'] + '.stdout | guac_changed'


def test_group_sql_quotes_names():
    assert "VALUES ('Ops'' desk', 'ORGANIZATIONAL')" in guacamole.guac_groups_sql(["Ops' desk", 'B'])
    users = guacamole.guac_user_groups_sql(["Team 'A'"])
    assert users.count("'Team ''A'''") == 2
    grants = guacamole.guac_group_permissions_sql({"Ops' desk": ["Team 'A'", 'B'], 'Empty': []}, {"Ops' desk": 4})
    assert "SELECT e.entity_id, 4, 'READ'" in grants and "IN ('Team ''A''','B')" in grants
    assert grants.count('INSERT') == 1
    with pytest.raises(ValueError, match='no id'):
        guacamole.guac_group_permissions_sql({'New': ['B']}, {})


@pytest.mark.parametrize('first,last,changed', [('a', 'a', False), ('a', 'b', True), ('a', None, True), (None, None, True)])
def test_changed_compares_the_two_checksums(first, last, changed):
    out = '\n'.join(' state:%s\n(1 row)\nDO' % (c * 32) for c in (first, last) if c)
    assert guacamole.guac_changed(out) is changed
    sql = guacamole.guac_report_change('SELECT 1;')
    assert sql.count("'state:'") == 2 and sql.index("'state:'") < sql.index('SELECT 1;') < sql.rindex("'state:'")


def test_sql_quotes_every_value():
    conn = {'name': "O'Brien's box", 'group': "Ops' desk", 'protocol': 'ssh', 'hostname': "h'st", 'port': '22',
            'username': "u'ser", 'password': "p'w", 'command': "echo 'hi'", 'user_groups': ["Team 'A'"]}
    sql = guacamole.guac_connections_sql([conn], {"Ops' desk": 4}, SSH_DEFAULTS)
    for literal in ("'O''Brien''s box'", "'h''st'", "'u''ser'", "'p''w'", "'echo ''hi'''"):
        assert literal in sql
    assert 'private-key' not in sql  # a password replaces the key
    assert "parent_id = 4" in sql
    perms = guacamole.guac_permissions_sql([conn], {"Ops' desk": 4}, ["Admin's"])
    assert "IN ('Team ''A''','Admin''s')" in perms
    assert "RAISE NOTICE 'Connection not found: O''Brien''s box';" in perms


def test_sql_private_key_and_vnc_password():
    ssh = {'name': 'S', 'group': 'G', 'protocol': 'ssh', 'hostname': 'h', 'user_groups': []}
    vnc = {'name': 'V', 'group': 'G', 'protocol': 'vnc', 'hostname': 'h', 'password': 'pw', 'user_groups': []}
    defaults = dict(SSH_DEFAULTS, private_key="-----BEGIN-----\nit's\n-----END-----", enable_sftp=False)
    sql = guacamole.guac_connections_sql([ssh, vnc], {'G': 1}, defaults)
    assert "'-----BEGIN-----\nit''s\n-----END-----'" in sql
    assert "'enable-sftp', 'false'" in sql
    assert "'port', '22'" in sql and "'port', '5900'" in sql
    assert sql.count("'password', 'pw'") == 1
    assert "'username'" in sql.split('DO $$')[1] and "'username'" not in sql.split('DO $$')[2]


def test_sql_parses_as_postgres():
    """The PostgreSQL parser (pglast) accepts every statement and every DO body, quotes and '%' included."""
    pglast = pytest.importorskip('pglast')
    conns = [{'name': "O'Brien", 'group': 'G', 'protocol': 'ssh', 'hostname': 'h', 'password': "p'w",
              'command': 'x', 'user_groups': ["A'"]},
             {'name': 'V', 'group': 'G', 'protocol': 'vnc', 'hostname': 'h', 'password': 'pw', 'user_groups': []},
             {'name': '50% K', 'group': 'G', 'protocol': 'ssh', 'hostname': 'h', 'user_groups': []}]
    defaults = dict(SSH_DEFAULTS, private_key="k'ey\nline")

    def parse(sql):
        stmts = pglast.parser.parse_sql(sql)
        for s in stmts:
            pglast.parse_plpgsql('CREATE FUNCTION f() RETURNS void LANGUAGE plpgsql AS $f$'
                                 + s.stmt.args[0].arg.sval + '$f$;')
        return len(stmts)

    assert parse(guacamole.guac_connections_sql(conns, {'G': 2}, defaults)) == 3
    assert parse(guacamole.guac_permissions_sql(conns, {'G': 2}, ['Adm'])) == 3
    with pytest.raises(pglast.parser.ParseError):  # what the old Jinja wrote for a name with a quote
        parse("DO $$ BEGIN INSERT INTO t VALUES ('O'Brien'); END $$;")


def test_sql_refuses_what_it_cannot_write_safely():
    conn = {'name': 'S', 'group': 'G', 'protocol': 'vnc', 'hostname': 'h', 'user_groups': []}
    with pytest.raises(ValueError, match='no id'):
        guacamole.guac_connections_sql([conn], {}, SSH_DEFAULTS)
    with pytest.raises(ValueError, match='no id'):
        guacamole.guac_permissions_sql([conn], {}, [])
    with pytest.raises(ValueError, match=r'\$\$'):
        guacamole.guac_connections_sql([dict(conn, password='a$$b')], {'G': 1}, SSH_DEFAULTS)
    assert guacamole.guac_connections_sql([], {}, SSH_DEFAULTS) == ''
    assert "'Connection not found: 100%% S'" in guacamole.guac_permissions_sql(
        [dict(conn, name='100% S')], {'G': 1}, [])


# ── guac_retire_plan ────────────────────────────────────────────────────────────

RETIRE_EXTRA = [
    {'name': 'Red-5', 'hostname': '10.0.0.50', 'group': 'Hosted Desktops', 'user_groups': ['Guac-Red5', 'Shared']},
    {'name': 'Sandbox root', 'vm_ref': 'sandbox', 'group': 'Hosted Desktops', 'user_groups': ['Guac-Sandbox-Root']},
    {'name': 'Sandbox web', 'vm_ref': 'sandbox', 'user_groups': ['Shared', 'Guac-Sandbox']},
    {'name': 'NAS shell', 'host_ref': 'nas', 'group': 'NAS'},
]
RETIRE_CASES = {
    'vm-with-extras': ('sandbox', VM_DEFINITIONS['sandbox'], ['Admins']),
    'host-with-extra': ('nas', HOST_DEFINITIONS['nas'], []),
    'admin-group-kept': ('apps', VM_DEFINITIONS['apps'], ['Guac-Apps']),
    'no-guacamole-block': ('plain', VM_DEFINITIONS['plain'], []),
    'guacamole-none': ('odd', {'guacamole': None}, []),
    'unnamed-block': ('odd', {'guacamole': {'group': 'X', 'user_groups': ['Y']}}, []),
}


def _retire_vars(key, definition, admins, extras=None, drop=()):
    out = {'_gr_key': key, '_gr_def': definition, 'guacamole_extra_connections': RETIRE_EXTRA if extras is None else extras,
           'guacamole_admin_groups': admins, 'pve_definitions': PVE_DEFINITIONS, 'vm_definitions': VM_DEFINITIONS,
           'host_definitions': HOST_DEFINITIONS, 'container_definitions': CONTAINER_DEFINITIONS}
    for k in drop:
        out.pop(k)
    return out


def _retire_check(variables):
    want = as_data(render(orig.GUAC_RETIRE_PLAN, variables))
    current = as_data(render(call_site('tasks/guacamole/guacamole_retire.yaml', '_gr_plan', 'guac_retire_plan'),
                             variables))
    v = variables
    direct = as_data(guacamole.guac_retire_plan(
        v['_gr_def'], v['_gr_key'], v.get('guacamole_extra_connections', []),
        [v.get(k, {}) for k in ('pve_definitions', 'vm_definitions', 'host_definitions', 'container_definitions')],
        v.get('guacamole_admin_groups', [])))
    for got in (current, direct):
        # remove/keep came out of Ansible's set-based difference (set order): compare them as sets
        assert {k: got[k] for k in ('conns', 'extras')} == {k: want[k] for k in ('conns', 'extras')}
        for k in ('remove', 'keep'):
            assert sorted(got[k]) == sorted(want[k]) and len(set(got[k])) == len(got[k])
    return direct


@pytest.mark.parametrize('case', sorted(RETIRE_CASES))
def test_retire_plan_matches_original(case):
    _retire_check(_retire_vars(*RETIRE_CASES[case]))


def test_retire_plan_optional_vars_missing():
    _retire_check(_retire_vars('sandbox', VM_DEFINITIONS['sandbox'], [], drop=(
        'guacamole_extra_connections', 'guacamole_admin_groups', 'pve_definitions', 'container_definitions')))


def test_retire_plan_real_definitions(repo_vars):
    for key, d in list(repo_vars['vm_definitions'].items())[:12] + list(repo_vars['host_definitions'].items())[:12]:
        if not isinstance(d, dict):
            continue
        variables = {'_gr_key': key, '_gr_def': d,
                     'guacamole_extra_connections': repo_vars['guacamole_extra_connections'],
                     'guacamole_admin_groups': repo_vars['guacamole_admin_groups'],
                     'pve_definitions': repo_vars['pve_definitions'], 'vm_definitions': repo_vars['vm_definitions'],
                     'host_definitions': repo_vars['host_definitions'],
                     'container_definitions': repo_vars['container_definitions']}
        _retire_check(variables)


def test_retire_plan_unit():
    plan = guacamole.guac_retire_plan(VM_DEFINITIONS['sandbox'], 'sandbox', RETIRE_EXTRA,
                                      [PVE_DEFINITIONS, VM_DEFINITIONS, HOST_DEFINITIONS, CONTAINER_DEFINITIONS],
                                      ['Admins'])
    assert plan['conns'] == [
        {'name': 'Sandbox', 'group': 'Hosted Desktops', 'source': 'definition'},
        {'name': 'Sandbox root', 'group': 'Hosted Desktops', 'source': 'guacamole.yaml extra entry'},
        {'name': 'Sandbox web', 'group': '', 'source': 'guacamole.yaml extra entry'}]
    assert plan['extras'] == ['Sandbox root', 'Sandbox web']
    assert plan['remove'] == ['Guac-Sandbox', 'Guac-Sandbox-Root']       # Shared is still used by Red-5
    assert plan['keep'] == ['Shared']


def test_filters_do_not_mutate_inputs():
    before = copy.deepcopy((PVE_DEFINITIONS, VM_DEFINITIONS, HOST_DEFINITIONS, CONTAINER_DEFINITIONS, EXTRA))
    desired = _desired_by_filters(_sync_vars())
    guacamole.guac_rewrite_self(desired, GUAC_HOST, '10.0.0.40')
    guacamole.guac_group_user_groups(desired, ['Admins'])
    assert (PVE_DEFINITIONS, VM_DEFINITIONS, HOST_DEFINITIONS, CONTAINER_DEFINITIONS, EXTRA) == before


@pytest.mark.parametrize('items', [['Ops', 'ops', 'Admins'], ['a', 'b', 'a'], []])
def test_unique_matches_jinja(items):
    assert guacamole._unique(items) == render('{{ x | unique }}', {'x': items})

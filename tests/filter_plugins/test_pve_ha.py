"""filter_plugins/pve_ha.py: the HA migration wait before a cluster node reboots (tasks/update/reboot.yaml).

The samples follow the Proxmox API GET /cluster/ha/status/current (pvesh get ... --output-format json): a list of
objects with `id` and `type` (quorum | master | lrm | service); service entries carry `sid`, `node` (where the
service is now), `state` (the HA manager's service state), `crm_state` and `request_state`. Node names are
anonymised.
"""

import json
import re

import pve_ha
import pytest
import yaml
from conftest import ROOT, render

NODE = 'node-b'


def _svc(sid, node, state, request_state='started'):
    return {'id': 'service:' + sid, 'type': 'service', 'sid': sid, 'node': node, 'state': state,
            'crm_state': state, 'request_state': request_state, 'max_relocate': 1, 'max_restart': 1,
            'failback': 1, 'status': '%s (%s, %s)' % (sid, node, state)}


HEADER = [
    {'id': 'quorum', 'type': 'quorum', 'node': 'node-a', 'status': 'OK', 'quorate': 1},
    {'id': 'master', 'type': 'master', 'node': 'node-a', 'status': 'node-a (active, Wed Dec  9 10:00:00 2026)',
     'timestamp': 1796810400},
    {'id': 'lrm:node-a', 'type': 'lrm', 'node': 'node-a', 'status': 'active (Wed Dec  9 10:00:00 2026)'},
    {'id': 'lrm:node-b', 'type': 'lrm', 'node': 'node-b',
     'status': 'maintenance mode (Wed Dec  9 10:00:00 2026)'},
]

# Right after `node-maintenance enable`: one guest migrating away, one still queued on the node.
MIGRATING = HEADER + [
    _svc('vm:100', 'node-b', 'migrate'),
    _svc('vm:101', 'node-b', 'started'),
    _svc('vm:200', 'node-a', 'started'),
]
# All running guests moved; a stopped one and one in error stay behind (nothing to keep alive).
SETTLED = HEADER + [
    _svc('vm:100', 'node-a', 'started'),
    _svc('vm:101', 'node-c', 'started'),
    _svc('vm:200', 'node-a', 'started'),
    _svc('vm:300', 'node-b', 'stopped', request_state='stopped'),
    _svc('ct:301', 'node-b', 'error'),
]
# This node is clear, but another guest is still moving between two other nodes.
OTHER_MOVE = HEADER + [
    _svc('vm:100', 'node-a', 'started'),
    _svc('vm:400', 'node-c', 'relocate'),
]


def test_migrating_blocks():
    assert pve_ha.ha_migration_blockers(MIGRATING, NODE) == ['vm:100@node-b=migrate', 'vm:101@node-b=started']


def test_settled_does_not_block():
    assert pve_ha.ha_migration_blockers(SETTLED, NODE) == []


def test_migration_elsewhere_blocks():
    assert pve_ha.ha_migration_blockers(OTHER_MOVE, NODE) == ['vm:400@node-c=relocate']


@pytest.mark.parametrize('state', ['request_stop', 'request_start', 'fence', 'recovery', 'freeze', 'queued'])
def test_transitional_states_on_the_node_block(state):
    assert pve_ha.ha_migration_blockers(HEADER + [_svc('vm:1', NODE, state)], NODE) == ['vm:1@%s=%s' % (NODE, state)]


def test_no_services_at_all():
    assert pve_ha.ha_migration_blockers(HEADER, NODE) == []
    assert pve_ha.ha_migration_blockers([], NODE) == []


@pytest.mark.parametrize('bad', [{'id': 'quorum'}, 'text', None, ['not-an-object']])
def test_unexpected_shape_raises(bad):
    with pytest.raises(TypeError):
        pve_ha.ha_migration_blockers(bad, NODE)


def _wait_task():
    for task in yaml.safe_load((ROOT / 'tasks' / 'update' / 'reboot.yaml').read_text()):
        if task.get('name') == 'Wait for HA guests to migrate off this node':
            return task
    raise AssertionError('tasks/update/reboot.yaml: HA migration wait task not found')


def test_update_systems_includes_the_reboot_file():
    """The wait only runs if update_systems.yaml still includes the file, in its update play."""
    plays = yaml.safe_load((ROOT / 'update_systems.yaml').read_text())
    found = []
    for play in plays:
        stack = list(play.get('tasks') or [])
        while stack:
            task = stack.pop()
            for key in ('block', 'rescue', 'always'):
                stack.extend(task.get(key) or [])
            if task.get('ansible.builtin.include_tasks') == 'tasks/update/reboot.yaml':
                found.append(task)
    assert len(found) == 1 and 'when' not in found[0]


def test_playbook_wait_uses_the_api_and_the_filter():
    task = _wait_task()
    assert task['ansible.builtin.command'] == 'pvesh get /cluster/ha/status/current --output-format json'
    assert 'ha_migration_blockers(ansible_facts.hostname)' in task['until']


@pytest.mark.parametrize('sample, settled', [(MIGRATING, False), (SETTLED, True), (OTHER_MOVE, False)])
def test_playbook_until_condition(sample, settled):
    """The task's own `until` expression, rendered by ansible-core with this repo's filters."""
    task = _wait_task()
    result = {'rc': 0, 'stdout': json.dumps(sample)}
    out = render('{{ ' + task['until'] + ' }}', {'_ha_migrate_wait': result, 'ansible_facts': {'hostname': NODE}})
    assert out is settled


def test_playbook_until_condition_when_pvesh_fails():
    task = _wait_task()
    result = {'rc': 255, 'stdout': ''}
    out = render('{{ ' + task['until'] + ' }}', {'_ha_migrate_wait': result, 'ansible_facts': {'hostname': NODE}})
    assert out is False


def test_old_grep_never_matched():
    """Why the old wait never waited: `ha-manager status` prints `service vm:100 (node-b, migrate)`, and the old
    check counted lines containing `node node-b,`, which that format never has."""
    ha_manager_status = '\n'.join(
        ['quorum OK', 'master node-a (active, Wed Dec  9 10:00:00 2026)',
         'lrm node-a (active, Wed Dec  9 10:00:00 2026)', 'lrm node-b (maintenance mode, Wed Dec  9 10:00:00 2026)']
        + ['service %s (%s, %s)' % (s['sid'], s['node'], s['state']) for s in MIGRATING if s['type'] == 'service'])
    assert len(re.findall('node %s,' % NODE, ha_manager_status)) == 0
    assert pve_ha.ha_migration_blockers(MIGRATING, NODE)   # while the services really were still there

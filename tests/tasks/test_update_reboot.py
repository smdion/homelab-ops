"""tasks/update/reboot.yaml, run for real against a stand-in cluster: the order of the steps, and what a failure leaves.

The reboot itself, the Beszel calls and the alert are replaced by a line in the call log, in a copy of the file.
"""
import json
import sys
from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import PLAYBOOK_BIN, Env, include
from test_cluster_whole import ceph, nodes

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

# One node (node-a) with one HA guest, which leaves in maintenance mode and comes back after it.
STUB = '''#!%(python)s
import json, os, sys
from pathlib import Path
base = Path(%(base)r)
me, args = os.path.basename(sys.argv[0]), sys.argv[1:]
log = base / 'calls'
calls = log.read_text().splitlines() if log.exists() else []
line = ' '.join([me, *args])
if me == 'pvesh':
    if args[1] == '/cluster/status':
        print((base / 'nodes.json').read_text())
    else:
        away = [c for c in calls if 'node-maintenance' in c][-1:] == ['ha-manager crm-command node-maintenance enable node-a']
        node = 'node-b' if away and not (base / 'guest_stays').exists() else 'node-a'
        print(json.dumps([{'type': 'service', 'sid': 'vm:1', 'node': node, 'state': 'started', 'request_state': 'started'}]))
    sys.exit()
if me == 'ceph' and args[0] == 'status':
    print((base / 'ceph.json').read_text())
elif me == 'ceph' and args[0] == 'health':
    print('HEALTH_OK')
elif me == 'ceph' and args[:2] == ['osd', 'stat']:
    print('{"num_osds": 3, "num_up_osds": 3, "num_in_osds": 3}')
else:
    with log.open('a') as f:
        f.write(line + '\\n')
    if line == 'record reboot' and (base / 'reboot_fails').exists():
        sys.exit('did not come back')
'''


def _stand_ins(tasks):
    for task in tasks:
        for key in ('block', 'rescue', 'always'):
            _stand_ins(task.get(key) or [])
        file = task.get('ansible.builtin.include_tasks')
        if 'ansible.builtin.reboot' in task:
            del task['ansible.builtin.reboot']
            task['ansible.builtin.command'] = 'record reboot'
        elif file == 'tasks/monitoring/beszel_quiet.yaml':
            del task['ansible.builtin.include_tasks']
            task['ansible.builtin.command'] = 'record beszel ' + task.pop('vars')['beszel_quiet_action']
        elif file == 'tasks/common/notify.yaml':
            del task['ansible.builtin.include_tasks'], task['vars']
            task['ansible.builtin.command'] = 'record alert'
    return tasks


@pytest.fixture
def run(tmp_path):
    def call(group='pve', auto_reboot=True, flags=()):
        env = Env(tmp_path)
        env.inventory.write_text(env.inventory.read_text().replace('[docker_stacks]', '[%s]' % group))
        (tmp_path / 'nodes.json').write_text(json.dumps(nodes()))
        (tmp_path / 'ceph.json').write_text(json.dumps(ceph()))
        for flag in flags:
            (tmp_path / flag).touch()
        for name in ('pvesh', 'ceph', 'ha-manager', 'record'):
            (env.bin / name).write_text(STUB % {'python': sys.executable, 'base': str(tmp_path)})
            (env.bin / name).chmod(0o755)
        text = yaml.safe_dump(_stand_ins(yaml.safe_load((ROOT / 'tasks/update/reboot.yaml').read_text())), sort_keys=False)
        assert 'builtin.reboot' not in text    # never the real one: this runs on the machine of the tests
        (env.dir / 'reboot.yaml').write_text(text)
        rc, out = env.run([include('reboot.yaml')], extra={
            'ansible_facts': {'hostname': 'node-a'}, '_auto_reboot': auto_reboot, 'pve_ha_migrate_timeout_sec': 1,
            'pve_cluster_whole_retries': 1, 'pve_cluster_whole_delay': 0})
        log = tmp_path / 'calls'
        return rc, ' '.join(out.split()), log.read_text().splitlines() if log.exists() else []
    return call


ENTER = 'ha-manager crm-command node-maintenance enable node-a'
LEAVE = 'ha-manager crm-command node-maintenance disable node-a'
SET = ['ceph osd set noout', 'ceph osd set nobackfill', 'ceph osd set norebalance']
UNSET = ['ceph osd unset noout', 'ceph osd unset nobackfill', 'ceph osd unset norebalance']


def test_a_cluster_node_goes_out_of_service_and_comes_back(run):
    rc, out, calls = run()
    assert rc == 0, out
    assert calls == [ENTER, *SET, 'record beszel open', 'record reboot', *UNSET, LEAVE, 'record beszel close']


def test_another_host_only_reboots(run):
    rc, out, calls = run(group='ubuntu')
    assert rc == 0, out
    assert calls == ['record beszel open', 'record reboot', 'record beszel close']


@pytest.mark.parametrize('group', ['pve', 'pdm'])
def test_without_auto_reboot_it_only_alerts(run, group):
    rc, out, calls = run(group=group, auto_reboot=False)
    assert rc == 0, out
    assert calls == ['record alert']


def test_a_guest_that_stays_stops_the_reboot(run):
    rc, out, calls = run(flags=['guest_stays'])
    assert rc != 0
    assert 'Fail before the reboot when HA guests are still on this node: HA services did not leave node-a' in out
    assert calls == [ENTER, LEAVE]


def test_a_failed_reboot_leaves_no_flags_and_no_maintenance_mode(run):
    rc, out, calls = run(flags=['reboot_fails'])
    assert rc != 0
    assert 'Reboot machines that require: ' in out
    assert calls == [ENTER, *SET, 'record beszel open', 'record reboot', *UNSET, LEAVE]

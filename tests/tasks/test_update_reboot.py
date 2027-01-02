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
    if 'unset' in line and (base / 'cleanup_fails').exists():
        sys.exit('no answer from the cluster')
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
        elif file == 'tasks/update/reboot_pending.yaml':
            del task['ansible.builtin.include_tasks']
            task.pop('vars', None)
            task['ansible.builtin.command'] = 'record alert'
    return tasks


@pytest.fixture
def run(tmp_path):
    def call(group='pve', auto_reboot=True, flags=()):
        env = Env(tmp_path)
        host = env.inventory.read_text().replace('[docker_stacks]', '[%s]' % group)
        env.inventory.write_text(host + host.splitlines()[1].replace('localhost', 'second-node') + '\n')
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
    assert 'Reboot machines that require: ' in out and 'STILL SET' not in out
    assert calls == [ENTER, *SET, 'record beszel open', 'record reboot', *UNSET, LEAVE]
    assert 'changed: [localhost -> second-node' in out, out    # the node that did not come back cannot do it


def test_what_the_cleanup_could_not_take_off_is_in_the_alert(run):
    rc, out, calls = run(flags=['reboot_fails', 'cleanup_fails'])
    assert rc != 0
    assert 'STILL SET, take it off by hand: the Ceph flags noout, nobackfill and norebalance, or the maintenance mode of node-a' in out
    assert calls[-4:] == [*UNSET, LEAVE]    # one that fails does not stop the others


# ── the choice of the form: reboot=yes, reboot=no, or nothing ────────────────────────────────────────────────────────

PLAY = next(p for p in yaml.safe_load((ROOT / 'update_systems.yaml').read_text()) if '_auto_reboot' in p.get('vars', {}))
CHOICE = {k: PLAY['vars'][k] for k in ('_auto_reboot', '_reboot_asked')}


@pytest.mark.parametrize('given, own_rule, may, asked', [
    ({}, {}, True, False),
    ({}, {'update_auto_reboot': False}, False, False),
    ({'reboot': 'no'}, {}, False, False),
    ({'reboot': 'yes'}, {'update_auto_reboot': False}, True, True),
])
def test_the_choice_goes_before_the_rule_of_the_machine(tmp_path, given, own_rule, may, asked):
    check = {'ansible.builtin.assert': {'that': ['_auto_reboot | bool == %s' % may, '_reboot_asked | bool == %s' % asked]}}
    rc, out = Env(tmp_path).run([check], play_vars={**CHOICE, **own_rule}, extra=given)
    assert rc == 0, out


@pytest.mark.parametrize('choice, hosts, message', [
    ('no', ['a', 'b'], ''),
    ('yes', ['a'], ''),
    ('yes', ['a', 'b'], 'takes one machine at a time, and this run is for 2'),
    ('yes', [], 'takes one machine at a time'),
    ('', ['a'], 'it must be yes or no'),
    ('maybe', ['a'], 'it must be yes or no'),
])
def test_an_unclear_or_too_wide_choice_is_refused(tmp_path, choice, hosts, message):
    rc, out = Env(tmp_path).run([include('tasks/update/check_reboot_choice.yaml')],
                                extra={'reboot': choice, '_parked_scope': hosts})
    assert (rc != 0) == bool(message), out
    assert message in ' '.join(out.split())


def test_every_os_update_job_asks_about_the_restart():
    jobs = [t for t in yaml.safe_load((ROOT / 'vars/configs/semaphore_templates.yaml').read_text())['semaphore_templates']
            if t['playbook'] == 'update_systems.yaml']
    asks = {t['name'].split(' [')[0] for t in jobs if 'reboot' in [f['name'] for f in t.get('survey') or []]}
    assert asks == {'Update — Ubuntu', 'Update — Proxmox', 'Update — PiKVM'}


@pytest.mark.parametrize('choice, update_rc, ro_rc, after', [
    ({}, 0, 0, ['ro']),
    ({}, 100, 0, ['record reboot']),
    ({}, 0, 1, ['ro', 'record reboot']),
    ({'reboot': 'no'}, 0, 0, ['ro']),
    ({'reboot': 'no'}, 100, 0, ['ro', 'record alert']),
    ({'reboot': 'no'}, 0, 1, ['ro', 'record alert']),
    ({'reboot': 'yes'}, 0, 0, ['record reboot', 'ro']),
    ({'reboot': 'yes'}, 100, 0, ['record reboot']),
])
def test_pikvm_restarts_as_chosen_and_is_read_only_again(tmp_path, choice, update_rc, ro_rc, after):
    env = Env(tmp_path)
    # systemctl and pacman too: in dash, `&>` makes the tailscale step run, and it must not reach the machine of the tests
    codes = {'rw': 0, 'ro': ro_rc, 'pikvm-update': update_rc, 'pacman': 0, 'systemctl': 0, 'record': 0}
    for name, code in codes.items():
        (env.bin / name).write_text('#!/bin/sh\necho "$(basename "$0")${1:+ $*}" >> %s\nexit %d\n' % (tmp_path / 'calls', code))
        (env.bin / name).chmod(0o755)
    text = yaml.safe_dump(_stand_ins(yaml.safe_load((ROOT / 'tasks/update/pikvm.yaml').read_text())), sort_keys=False)
    assert 'builtin.reboot' not in text
    (env.dir / 'pikvm.yaml').write_text(text)
    rc, out = env.run([include('pikvm.yaml')], play_vars=CHOICE, extra=choice)
    assert rc == 0, out
    calls = [c for c in (tmp_path / 'calls').read_text().splitlines() if not c.startswith(('pacman', 'systemctl'))]
    assert calls == ['rw', 'pikvm-update --no-reboot', *after]

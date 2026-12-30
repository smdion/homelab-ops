"""tasks/backup/pbs_second_copy.yaml run for real against a stub proxmox-backup-manager and a stub mount module.

What matters: the steps run in order, a failure says which step and why, and whatever happens the datastore ends in
maintenance and unmounted, because the caller switches the Synology off next.
"""

import json
import sys
from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import PLAYBOOK_BIN, Env, debug, include

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

PBS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'pbs_definitions.yaml').read_text())['pbs_definitions']
SECOND = dict(PBS['second_copy'], source='nas:/volume1/PBS')

MANAGER = '''#!%s
import os, sys
line = ' '.join(sys.argv[1:])
open(os.environ['STEPS'], 'a').write(line + '\\n')
if os.environ.get('FAIL') and line.startswith(os.environ['FAIL']):
    print('some log line')
    print('TASK ERROR: the reason')
    sys.exit(255)
if line.startswith('task list'):
    print(os.environ.get('RUNNING', '[]'))
if line.startswith('sync-job'):
    print(os.environ.get('SUMMARY', 'Summary: sync job pulled 1.500 GiB in 3121 chunks (average rate: 37.289 MiB/s)'))
''' % sys.executable
MOUNT = '''
import os
from ansible.module_utils.basic import AnsibleModule
m = AnsibleModule(argument_spec=dict(src={}, path={}, fstype={}, opts={}, state={}))
open(os.environ['STEPS'], 'a').write(m.params['state'] + '\\n')
if os.environ.get('FAIL') == m.params['state']:
    m.fail_json(msg='mount says no')
m.exit_json(changed=True)
'''


def copy(tmp_path, pbs='localhost', **env_vars):
    """([ok, mb, detail, in use] as the caller reads them, the steps that ran)"""
    env, steps, coll = Env(tmp_path), tmp_path / 'steps', tmp_path / 'coll'
    (env.bin / 'proxmox-backup-manager').write_text(MANAGER)
    (env.bin / 'proxmox-backup-manager').chmod(0o755)
    modules = coll / 'ansible_collections' / 'ansible' / 'posix' / 'plugins' / 'modules'
    modules.mkdir(parents=True)
    (modules / 'mount.py').write_text(MOUNT)
    # Beszel is tested in test_beszel_quiet_task.py; here only that the window opens and closes.
    tasks = env.dir / 'tasks'
    tasks.unlink()
    (tasks / 'monitoring').mkdir(parents=True)
    (tasks / 'backup').symlink_to(ROOT / 'tasks' / 'backup')
    (tasks / 'monitoring' / 'beszel_quiet.yaml').write_text(yaml.safe_dump([{
        'name': 'quiet', 'ansible.builtin.shell': 'echo quiet {{ beszel_quiet_action }} >> $STEPS'}]))
    env.inventory.write_text(env.inventory.read_text() + '[pbs]\n%s\n' % pbs)
    steps.write_text('')
    rc, out = env.run([include('tasks/backup/pbs_second_copy.yaml'),
                       debug('{{ "RESULT %s|%s|%s|%s" | format(_pbs_copy.ok, _pbs_copy.mb, _pbs_copy.detail,'
                             ' _pbs_in_use | default(false)) }}')],
                      play_vars={'pbs_definitions': {'second_copy': SECOND}, 'pbs_second_copy_poll': 1,
                                 'pbs_second_copy_umount_delay': 0},
                      env=dict(env_vars, STEPS=str(steps), ANSIBLE_COLLECTIONS_PATH=str(coll),
                               ANSIBLE_ASYNC_DIR=str(tmp_path / 'async')))
    assert rc == 0, out   # it must never fail the caller
    return out.split('RESULT ')[1].split('"')[0].split('|'), steps.read_text().splitlines()


AWAY = ['datastore update synology --maintenance-mode type=offline,message=Synology-is-off',
        'task list --output-format json', 'unmounted', 'quiet close']


def test_everything_in_order(tmp_path):
    result, steps = copy(tmp_path)
    assert result == ['True', '1536.0', '1.500 GiB copied, every new version read back', 'False']
    assert steps == ['quiet open', 'ephemeral', 'datastore update synology --delete maintenance-mode',
                     'sync-job run synology-weekly', 'prune-job run synology-weekly',
                     'verify synology --ignore-verified true --outdated-after 90',
                     'garbage-collection start synology', *AWAY]


def test_nothing_new(tmp_path):
    result, _ = copy(tmp_path, SUMMARY='Summary: sync job found no new data to pull')
    assert result == ['True', '0', 'nothing new to copy', 'False']


@pytest.mark.parametrize('step,name,why', [
    ('ephemeral', 'Mount the Synology folder', 'mount says no'),
    ('sync-job', 'Copy what is new', 'TASK ERROR: the reason'),
    ('verify', 'Read the new versions back and check every piece', 'TASK ERROR: the reason'),
])
def test_a_failure_names_the_step_and_still_puts_the_datastore_away(tmp_path, step, name, why):
    result, steps = copy(tmp_path, FAIL=step)
    assert result == ['False', '0', '%s: %s' % (name, why), 'False']
    assert steps[-4:] == AWAY
    assert not any(s.startswith('garbage') for s in steps)


def test_a_folder_that_stays_mounted_keeps_the_synology_on(tmp_path):
    result, steps = copy(tmp_path, FAIL='unmounted')
    assert result == ['False', '1536.0', '1.500 GiB copied, every new version read back. '
                      'Unmount the Synology folder: mount says no', 'True']
    assert steps[-1] == 'quiet close'


def test_only_what_still_works_on_this_datastore_is_stopped(tmp_path):
    """The real worker ids: a sync names source and target, the others only their datastore."""
    running = [('sync', '-:unraid:synology::synology-weekly'), ('verify', 'synology'), ('backup', 'unraid:vm/400'),
               ('other', 'synology-old'), ('none', None)]
    _, steps = copy(tmp_path, FAIL='sync-job', RUNNING=json.dumps(
        [{'upid': 'UPID:' + name, 'worker_id': wid, 'worker_type': name} for name, wid in running]))
    assert [s for s in steps if s.startswith('task stop')] == ['task stop UPID:sync', 'task stop UPID:verify']


def test_a_backup_server_that_is_down_stops_nothing(tmp_path):
    result, steps = copy(tmp_path, pbs='gone ansible_host=127.0.0.1 ansible_port=1 ansible_connection=ssh')
    assert result == ['False', '0', 'Stop when the backup server does not answer: gone does not answer', 'False']
    assert steps == []


def test_the_definitions_fit_together():
    """The run starts jobs by name, never lets a schedule start them, and never mirrors a deletion."""
    sync, prune = PBS['sync_jobs'][SECOND['sync_job']], PBS['prune_jobs'][SECOND['prune_job']]
    assert sync['store'] == prune['store'] == SECOND['datastore']
    assert sync['remote-store'] == PBS['pve_storage_datastore'] != SECOND['datastore']
    assert 'schedule' not in sync and prune['disable'] is True and sync['remove-vanished'] is False
    # Inside the mount, not the mount itself: else PBS would write to its own disk while the Synology is not mounted.
    assert PBS['datastores'][SECOND['datastore']]['path'].startswith(SECOND['mount'] + '/')


def test_vm_images_never_go_to_b2():
    """Owner, 2026-12-29. backup_offsite.yaml uploads the shares listed here."""
    shares = yaml.safe_load((ROOT / 'vars/definitions/backup_definitions.yaml').read_text())['backup_definitions']['shares']
    assert not {'pbs', 'domains', 'synology'} & {s.lower() for s in shares}

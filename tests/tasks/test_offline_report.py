"""The end of backup_offline.yaml: one alert for the whole run and one log row per folder.

The real steps run; only notify.yaml and log_mariadb.yaml are replaced by a line in a file with what they were given.
"""

import json
import sys
from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import PLAYBOOK_BIN, Env, playbook_task

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import offline_report  # noqa: E402

STEPS = ['Judge the copy check', 'List what happened to each folder', 'Send the alert of the run',
         'Log each folder to MariaDB', 'Log the VM images to MariaDB']
SIZE = 'files: source=5 offline=5\n\nTotal file size: 9 bytes\nTotal transferred file size: %s bytes\n'
GOOD = [{'item': 'Backup', 'rc': 0, 'stdout': SIZE % '69,627,312,804'}, {'item': 'Data', 'rc': 0, 'stdout': SIZE % '0'},
        {'item': 'Photos', 'rc': 0, 'stdout': SIZE % '879,325,184'}]
VM = {'ok': True, 'mb': 15640.58, 'detail': '15.274 GiB copied, every new version read back'}
CHECK = {'rc': 0, 'stdout': json.dumps({'files': 8213, 'bytes': 47 * 1024 ** 3, 'problem_count': 0, 'problems': [],
                                        'complete': True})}


def end_of_run(tmp_path, results, **state):
    """(the alerts, the log rows) of a run that got this far"""
    env, sink = Env(tmp_path), tmp_path / 'sink'
    tasks = env.dir / 'tasks'
    tasks.unlink()
    (tasks / 'common').mkdir(parents=True)
    for name, keys in (('notify', ['name', 'operation', 'status', 'detail', 'color', 'fields', 'timestamp']),
                       ('log_mariadb', ['application', 'file_name', 'file_size', 'backup_level'])):
        prefix = 'discord_' if name == 'notify' else 'log_'
        given = '{{ {%s} | to_json }}' % ', '.join("'%s': %s%s" % (k, prefix, k) for k in keys)
        (tasks / 'common' / (name + '.yaml')).write_text(yaml.safe_dump([{
            'name': name, 'ansible.builtin.lineinfile': {'path': '%s.%s' % (sink, name), 'line': given, 'create': True}}]))
    play_vars = dict({'_sync_results': results, 'sync_failed': any(r['rc'] for r in results), 'backup_name': 'Synology',
                      '_synology_off': True, 'vault_ha_shutdown_button': 'button.nas', 'discord_color_success': 'green',
                      'discord_color_failure': 'red',
                      'backup_definitions': {'shares': ['Backup', 'Data', 'Photos']}}, **state)
    rc, out = env.run([playbook_task('tasks/backup/offline_report.yaml', s) for s in STEPS], gather=True, play_vars=play_vars)
    assert rc == 0, out
    read = [[json.loads(line) for line in Path('%s.%s' % (sink, n)).read_text().splitlines()]
            for n in ('notify', 'log_mariadb')]
    return read[0], read[1]


needs_ansible = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')


@needs_ansible
def test_a_good_run_is_one_alert_and_a_row_per_folder(tmp_path):
    alerts, rows = end_of_run(tmp_path, GOOD, _pbs_copy=VM, _copy_check=CHECK, _synology_still_up=False)
    (alert,) = alerts
    assert (alert['name'], alert['operation'], alert['status'], alert['color']) == ('Synology', 'Sync', 'successful', 'green')
    assert alert['detail'] == '3 folders and the VM images are up to date'
    fields = {f['name']: f['value'] for f in alert['fields']}
    assert fields.pop('Duration').startswith('1 min, started at ')
    assert fields == {'✅ Backup': '64.8 GiB copied', '✅ Data': 'nothing new', '✅ Photos': '838.6 MiB copied',
                      '✅ VM images': VM['detail'], '✅ Files read back': '8213 files read back and equal, 47.0 GiB',
                      '✅ Synology': 'switched off'}
    day = alert['timestamp'][:4]
    assert [(r['application'], r['file_size']) for r in rows] == [
        ('Synology Backup', 66401.78), ('Synology Data', 0.0), ('Synology Photos', 838.59), ('VM Images', 15640.58)]
    assert all(r['file_name'].startswith('sync_') and day in r['file_name'] for r in rows)


@needs_ansible
def test_a_failed_folder_is_named_and_keeps_its_own_row(tmp_path):
    bad = {'item': 'Data', 'rc': 23, 'stdout': SIZE % '10' + 'rsync error: some files could not be transferred (code 23)'}
    alerts, rows = end_of_run(tmp_path, [GOOD[0], bad, GOOD[2]], _pbs_copy=VM, _copy_check=CHECK)
    (alert,) = alerts
    assert (alert['status'], alert['color'], alert['detail']) == ('failed', 'red', 'not copied: folder Data')
    assert {f['name']: f['value'] for f in alert['fields']}['❌ Data'] == (
        'not copied completely, rsync exit code 23: rsync error: some files could not be transferred (code 23)')
    assert [r['file_name'].split('_20')[0] for r in rows] == ['sync_Backup', 'FAILED_sync_Data', 'sync_Photos', 'sync_VM-Images']


@needs_ansible
def test_a_run_that_stops_before_the_first_folder_fails_every_folder(tmp_path):
    alerts, rows = end_of_run(tmp_path, [], sync_failed=True)
    (alert,) = alerts
    assert (alert['status'], alert['detail']) == ('failed', 'stopped before the first folder, no folder copied')
    assert [r['application'] for r in rows] == ['Synology Backup', 'Synology Data', 'Synology Photos']
    assert all(r['file_name'].startswith('FAILED_') for r in rows)


@needs_ansible
@pytest.mark.parametrize('state, detail, synology', [
    ({'_synology_still_up': True}, 'the Synology did not switch off',
     'still answers after the shutdown request (Home Assistant entity button.nas)'),
    ({'_pbs_in_use': True, '_synology_off': False, '_pbs_copy': dict(VM, ok=False)},
     'the VM images went wrong; the Synology did not switch off',
     'left on: the backup server may still use it. Switch it off by hand once that has ended'),
    ({'_synology_off': False}, '3 folders are up to date', 'left on, as asked (synology_skip_shutdown)'),
])
def test_the_alert_says_what_became_of_the_synology(tmp_path, state, detail, synology):
    (alert,), _ = end_of_run(tmp_path, GOOD, **state)
    assert alert['detail'] == detail
    assert {f['name'][2:]: f['value'] for f in alert['fields']}['Synology'] == synology


PARTS = ['offline_retention', 'synology_on', 'offline_sync', 'pbs_second_copy', 'synology_off', 'offline_report']


@needs_ansible
@pytest.mark.parametrize('broken, check, ran, end', [
    ('', False, PARTS, ''),
    ('offline_sync', False, PARTS, 'Offline sync failed'),
    ('synology_on', False, [p for p in PARTS if p != 'offline_sync'], 'Offline sync failed'),
    ('', True, ['offline_retention'], 'Dry run, nothing was changed. 0 old files'),
])
def test_the_synology_goes_off_and_the_run_reports_whatever_failed(tmp_path, broken, check, ran, end):
    """The real playbook steps with each part replaced by a line in a file: a failure inside a part must not skip the rest."""
    env, sink = Env(tmp_path), tmp_path / 'sink'
    (env.dir / 'tasks').unlink()
    (env.dir / 'tasks' / 'backup').mkdir(parents=True)
    sets = {'offline_retention': {'_prune_files': []}, 'synology_on': {'_nfs_up': {'changed': False}}}
    for part in PARTS:
        steps = [{'name': part, 'ansible.builtin.lineinfile': {'path': str(sink), 'line': part, 'create': True},
                  'check_mode': False},
                 {'name': 'facts', 'ansible.builtin.set_fact': sets.get(part, {'_%s' % part: True})}]
        if part == broken:
            steps.append({'name': 'break', 'ansible.builtin.fail': {'msg': 'broken on purpose'}})
        (env.dir / 'tasks' / 'backup' / (part + '.yaml')).write_text(yaml.safe_dump(steps))
    rc, out = env.run(yaml.safe_load((ROOT / 'backup_offline.yaml').read_text())[0]['tasks'], check=check, play_vars={
        'vault_synology_name': 'nas', 'synology_mount_path': '/x', 'backup_definitions': {'shares': ['Data']}})
    assert sink.read_text().split() == ran, out
    assert (rc != 0) == bool(broken) and end in out, out


def test_other_failures():
    off = {'ok': True, 'detail': 'switched off'}
    folders = offline_report.offline_folders(GOOD + [{'item': 'Empty', 'rc': 3, 'stdout': 'GUARD: source has no files'}])
    assert folders[3]['text'] == 'not copied: the source is empty or far smaller than the offline copy'
    out = offline_report.offline_alert(folders[:3], {}, {'ok': False, 'detail': '1 of 9 files bad'}, off, True, 9660, '05:00')
    assert out['detail'] == 'a step after the folders failed; the offline copy is not the same as the source'
    assert out['fields'][-1]['value'] == '2 h 41 min, started at 05:00'
    assert offline_report.offline_folders([{'item': 'x', 'rc': 0, 'stdout': SIZE % '409,600'}])[0]['text'] == 'under 1 MiB copied'

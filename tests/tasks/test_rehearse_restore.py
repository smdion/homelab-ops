"""rehearse_restore.yaml against the stand-in Proxmox API of test_restore_vm_image.py.

The guest agent of the stand-in really runs what it is given: files/restore/look_inside.py, with a stub docker. Nothing
talks to a real Proxmox host, and the stand-in fails the test when the copy gets a network beside the VM that runs.
"""
import json
import os
import shutil
import subprocess
import sys

import pytest

from test_restore_vm_image import NET, ROOT, _ansible, _bin, _play_vars, pve  # noqa: F401

DOCKER = '''#!%s
import os, sys
a = sys.argv[1:]
if a[0] == 'ps':
    print('postgres\\tUp 2 minutes (healthy)\\nmariadb\\tUp 2 minutes\\nswag\\tExited (1) 1 minute ago')
elif a[1] == 'postgres' and a[a.index('-d') + 1] == os.environ.get('LOST_DB'):
    sys.exit('psql: error: FATAL:  database "%%s" does not exist' %% os.environ['LOST_DB'])
else:
    assert a[1] == 'postgres' or 'MYSQL_ROOT_PASSWORD' in a[4]
    print(7)
'''


def server(container, postgres, names, host='core.test'):
    return {'db_host': host, 'db_container_name': container, 'db_username': 'u', 'db_password': 'secret-word',
            'is_postgres': postgres, 'db_names': names}


def rehearse(tmp_path, pve, given=None, allowed=True, check=False, lost_db='', boots=True):  # noqa: F811
    if not _bin('ansible-playbook'):
        pytest.skip('ansible-playbook not installed')
    tasks, sink, bin_ = tmp_path / 'tasks', tmp_path / 'sink', tmp_path / 'bin'
    sink.write_text('')
    for d in ('common', 'pve', 'restore', 'vm'):
        (tasks / d).mkdir(parents=True)
    for n in ('restore_vm_image', 'look_inside_vm', 'pve_api_call', 'wait_task', 'resolve_pve_node'):
        (tasks / 'pve' / (n + '.yaml')).symlink_to(ROOT / 'tasks' / 'pve' / (n + '.yaml'))
    for d in ('filter_plugins', 'files'):
        (tmp_path / d).symlink_to(ROOT / d)
    for path, line in (('common/notify', '{{ {"status": discord_status, "text": discord_fields[0].value} | to_json }}'),
                       ('restore/log_restore', '{{ {"status": restore_status, "op": restore_operation, "file": restore_source_file} | to_json }}')):
        (tasks / (path + '.yaml')).write_text(json.dumps([{
            'name': path, 'ansible.builtin.lineinfile': {'path': str(sink), 'line': line, 'create': True}}]))
    for path in ('common/pre_task_assertions', 'common/resolve_semaphore_task', 'pve/resolve_pve_api'):
        (tasks / (path + '.yaml')).write_text('[]\n')
    (tasks / 'vm' / 'destroy_vm.yaml').write_text(json.dumps([
        {'name': 'its name', 'ansible.builtin.assert': {'that': '_destroy_name == "test-vm" ~ (_destroy_vmid | int - 1300)'}},
        {'name': 'delete', 'ansible.builtin.include_tasks': 'tasks/pve/pve_api_call.yaml', 'vars': {
            'pve_api_path': '/api2/json/nodes/n1/qemu/{{ _destroy_vmid }}', 'pve_api_method': 'DELETE'}}]))
    (tmp_path / 'vars' / 'configs' / 'jobs').mkdir(parents=True)
    (tmp_path / 'vars' / 'configs' / 'jobs' / 'test_network.yaml').write_text(json.dumps({'rehearsals_allowed': allowed}))
    shutil.copy(ROOT / 'rehearse_restore.yaml', tmp_path)
    bin_.mkdir()
    (bin_ / 'docker').write_text(DOCKER % sys.executable)
    (bin_ / 'docker').chmod(0o755)
    looks = {}

    def agent(action, form):
        if action == 'ping':
            return (200, {}) if boots else (500, None)
        if action == 'exec':
            assert form['command'][:2] == ['python3', '-'] and 'secret-word' not in json.dumps(form)
            env = dict(os.environ, PATH='%s:%s' % (bin_, os.environ['PATH']), LOST_DB=lost_db)
            p = subprocess.run([sys.executable] + form['command'][1:], input=form['input-data'], env=env, text=True,
                               capture_output=True, timeout=60, check=False)
            looks[7] = {'exited': 1, 'exitcode': p.returncode, 'out-data': p.stdout, 'err-data': p.stderr}
            return 200, {'pid': 7}
        return 200, looks[int(form['pid'])]
    pve.agent = agent

    core = {'vm_id': 400, 'vm_name': 'core', 'vm_hostname': 'core.test', 'vm_memory_mb': 16384, 'backup': {'pbs': 'pool'},
            'stacks': ['databases']}
    extra = _play_vars(pve, {
        'vm_definitions': {'core': core, 'sandbox': dict(core, backup={'none': 'x'})}, 'controller_fqdn': 'ctl',
        'db_servers': {'pg': server('postgres', True, ['authentik', 'sonarr-log']), 'my': server('mariadb', False, ['semaphore']),
                       'nas': server('postgres', True, ['immich'], 'nas.test')},
        'vm_test_slot_base': 1300, 'vm_test_slot_count': 10, 'discord_color_success': 1, 'discord_color_failure': 2,
        'look_boot_timeout': 2, 'look_wait': 1, 'vm_name': 'core'})
    for name in ('_ri_vmid', '_ri_name'):
        del extra[name]         # the playbook's own to give
    (tmp_path / 'extra.json').write_text(json.dumps(dict(extra, **(given or {}))))
    rc, out = _ansible(tmp_path, 'rehearse_restore.yaml', '-e', '@extra.json', *(['--check'] if check else []))
    return rc, ' '.join(out.split()), [json.loads(x) for x in sink.read_text().splitlines()]


def test_a_good_rehearsal_leaves_nothing_behind(tmp_path, pve):  # noqa: F811
    pve.vms[1300] = {'name': 'test-vm0', 'status': 'stopped', 'node': 'n1', 'config': {'name': 'test-vm0'}}
    before = json.dumps(pve.vms, sort_keys=True)
    rc, out, told = rehearse(tmp_path, pve)
    assert rc == 0, out
    alert, row = told
    assert alert['status'] == 'successful' and row == {'status': 'success', 'op': 'rehearse', 'file': 'pbs:backup/vm/400/new'}
    assert 'The image of 2026-12-30_010015, restored in ' in alert['text']
    assert 'it boots, 3 of 3 databases answer, with 21 tables, 2 of 3 containers run.' in alert['text']
    assert 'missing network: swag' in alert['text']
    assert json.dumps(pve.vms, sort_keys=True) == before
    created = pve.writes[0][2]
    assert (created['vmid'], created['name'], created['net0'], created['memory']) == (
        '1301', 'test-vm1', NET + ',link_down=1', '8192')
    assert {w[1].split('/')[3] for w in pve.writes[1:]} == {'1301'}, 'something else than the copy was written to'


@pytest.mark.parametrize('case,why', [
    ('lost database', 'WRONG: database postgres/sonarr-log: psql: error: FATAL: database "sonarr-log" does not exist'),
    ('does not boot', 'its guest agent did not answer within 2 seconds: it does not boot'),
    ('plugged in', 'Do NOT start it'),
])
def test_a_bad_image_fails_the_run_and_the_copy_goes_too(tmp_path, pve, case, why):  # noqa: F811
    pve.ignore_link = case == 'plugged in'
    rc, out, told = rehearse(tmp_path, pve, lost_db='sonarr-log' if case == 'lost database' else '',
                             boots=case != 'does not boot')
    assert rc != 0, out
    alert, row = told
    assert (alert['status'], row['status']) == ('failed', 'failed') and why in ' '.join(alert['text'].split()), alert
    assert sorted(pve.vms) == [400, 401]
    if case == 'plugged in':
        assert not [w for w in pve.writes if w[1].endswith('/start')]


def test_the_copy_can_stay(tmp_path, pve):  # noqa: F811
    rc, out, (alert, _) = rehearse(tmp_path, pve, {'keep': 'yes'})
    assert rc == 0 and 'Kept as asked: VM 1300, without a network' in alert['text'], out
    assert pve.vms[1300]['status'] == 'running' and pve.vms[1300]['config']['net0'].endswith(',link_down=1')


@pytest.mark.parametrize('case,why', [
    ('not allowed', 'rehearsals are not allowed'),
    ('no images', "got 'sandbox'. Valid: core"),
    ('no slot', 'every test slot (VM 1300 to 1309) is taken'),
    ('no memory', 'The copy needs 8192 MB of memory'),
])
def test_refuses_before_it_restores_anything(tmp_path, pve, case, why):  # noqa: F811
    if case == 'no slot':
        for n in range(1300, 1310):
            pve.vms[n] = {'status': 'stopped', 'node': 'n1', 'config': {'name': 'test-vm%d' % (n - 1300)}}
    if case == 'no memory':
        pve.used = 60 * 2**30
    rc, out, _ = rehearse(tmp_path, pve, {'vm_name': 'sandbox'} if case == 'no images' else None, allowed=case != 'not allowed')
    assert rc != 0 and why in out, out
    assert [w for w in pve.writes if w[0] == 'POST'] == []


def test_check_mode_works_while_rehearsals_are_not_allowed(tmp_path, pve):  # noqa: F811
    rc, out, told = rehearse(tmp_path, pve, allowed=False, check=True)
    assert rc == 0 and 'It would look for 3 databases in VM 1300' in out, out
    assert pve.writes == [] and told == []

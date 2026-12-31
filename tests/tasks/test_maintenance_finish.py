"""tasks/common/maintenance_finish.yaml: what a maintenance run or config deploy posts and logs, and that it fails after
a failure.

Run by ansible-playbook with notify.yaml and log_mariadb.yaml replaced by stubs that print the vars they were given.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
FINISH = 'tasks/common/maintenance_finish.yaml'
STUBS = {
    'notify.yaml': ['discord_name', 'discord_operation', 'discord_status', 'discord_detail', 'discord_color',
                    'discord_changes', 'discord_author', 'discord_fields'],
    'log_mariadb.yaml': ['log_table', 'log_hostname', 'log_application', 'log_type', 'log_subtype', 'log_status'],
}
VARS = {
    'maintenance_name': 'SWAG', 'maintenance_type': 'Servers', 'maintenance_subtype': 'Config',
    'semaphore_ext_url': 'https://semaphore.example', 'controller_fqdn': 'ansible.example',
    'discord_color_failure': 'red', 'discord_color_success': 'green', '_deploy_detail': 'Files: 2 changed',
}
DEPLOY = {'finish_what': 'SWAG config deploy', 'finish_host': '{{ controller_fqdn }}', 'finish_operation': 'Deploy',
          'finish_summary': '{{ _deploy_detail }}'}
RUN = {'finish_what': 'SWAG restart'}


def run_finish(tmp_path, include_vars, **play_vars):
    """Run the finish file; returns (exit code, {'notify': vars or None, 'log_mariadb': vars or None}, output)."""
    local = Path(sys.executable).parent / 'ansible-playbook'
    playbook_bin = str(local) if local.exists() else shutil.which('ansible-playbook')
    if not playbook_bin:
        pytest.skip('ansible-playbook not installed')
    common = tmp_path / 'tasks' / 'common'
    common.mkdir(parents=True)
    shutil.copy(ROOT / FINISH, common)
    for name, wanted in STUBS.items():
        out = tmp_path / (name.split('.')[0] + '.json')
        content = '{{ {' + ', '.join("'%s': %s" % (v, v) for v in wanted) + '} | to_json }}'
        (common / name).write_text(json.dumps([
            {'name': 'Record', 'ansible.builtin.copy': {'content': content, 'dest': str(out), 'mode': '0600'}}]))
    (tmp_path / 'play.yaml').write_text(json.dumps([{
        'name': 'finish test', 'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
        'vars': dict(VARS, ansible_python_interpreter=sys.executable, **play_vars),
        'tasks': [{'name': 'Finish', 'ansible.builtin.include_tasks': FINISH, 'vars': include_vars}]}]))
    env = dict(os.environ, ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
               ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false')
    env.pop('ANSIBLE_CONFIG', None)
    proc = subprocess.run([playbook_bin, '-i', 'localhost,', str(tmp_path / 'play.yaml')], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    seen = {}
    for name in STUBS:
        out = tmp_path / (name.split('.')[0] + '.json')
        seen[name.split('.')[0]] = json.loads(out.read_text()) if out.exists() else None
    return proc.returncode, seen, proc.stdout + proc.stderr


def test_a_deploys_success_is_posted_and_logged(tmp_path):
    code, seen, out = run_finish(tmp_path, DEPLOY, maintenance_failed=False)
    assert code == 0, out
    assert seen['notify'] == {
        'discord_name': 'SWAG', 'discord_operation': 'Deploy', 'discord_status': 'successful', 'discord_detail': '',
        'discord_changes': False, 'discord_color': 'green',
        'discord_author': 'ansible.example',
        'discord_fields': [{'name': '✅ Deploy', 'value': 'Files: 2 changed', 'inline': True}]}
    assert seen['log_mariadb'] == {
        'log_table': 'maintenance', 'log_hostname': 'ansible.example', 'log_application': 'SWAG', 'log_type': 'Servers',
        'log_subtype': 'Config', 'log_status': 'success'}


@pytest.mark.parametrize('quiet', [False, True])
def test_a_failed_deploy_is_always_posted_logged_and_fails_the_play(tmp_path, quiet):
    code, seen, out = run_finish(tmp_path, dict(DEPLOY, **({'finish_notify': False} if quiet else {})),
                                 maintenance_failed=True)
    assert code != 0
    assert 'SWAG config deploy failed — see notification for details' in out
    assert (seen['notify']['discord_status'], seen['notify']['discord_color']) == ('failed', 'red')
    assert seen['notify']['discord_detail'] == ''
    assert seen['notify']['discord_fields'][0]['name'] == '❌ Deploy'
    assert seen['log_mariadb']['log_status'] == 'failed'


def test_a_quiet_deploy_success_is_logged_but_not_posted(tmp_path):
    code, seen, out = run_finish(tmp_path, dict(DEPLOY, finish_notify=False), maintenance_failed=False)
    assert code == 0, out
    assert seen['notify'] is None
    assert seen['log_mariadb']['log_status'] == 'success'


def test_a_maintenance_success_is_logged_but_not_posted(tmp_path):
    code, seen, out = run_finish(tmp_path, RUN, maintenance_failed=False)
    assert code == 0, out
    assert seen['notify'] is None
    assert (seen['log_mariadb']['log_hostname'], seen['log_mariadb']['log_status']) == ('localhost', 'success')


def test_a_failed_maintenance_run_alerts_logs_and_fails_the_play(tmp_path):
    code, seen, out = run_finish(tmp_path, RUN, maintenance_failed=True)
    assert code != 0
    assert 'SWAG restart failed — see notification for details' in out
    assert seen['notify'] == {
        'discord_name': 'SWAG', 'discord_operation': 'Maintenance', 'discord_status': 'failed',
        'discord_detail': 'SWAG restart', 'discord_changes': False, 'discord_color': 'red',
        'discord_author': 'localhost', 'discord_fields': []}
    assert seen['log_mariadb']['log_status'] == 'failed'


def test_a_run_that_brings_something_to_its_state_posts_only_when_it_changed_something(tmp_path, monkeypatch):
    """finish_changes: the callback's record says whether a step changed something."""
    record = tmp_path / 'run.json'
    monkeypatch.setenv('ANSIBLE_RUN_LOG', str(record))
    include = dict(RUN, finish_changes=True)
    for name, data, posted in (('a', {}, False), ('b', {'localhost': {'changes': [], 'failures': []}}, False),
                               ('c', {'other': {'changes': ['Write'], 'failures': []}}, False),
                               ('d', {'localhost': {'changes': ['Write'], 'failures': []}}, True)):
        record.write_text(json.dumps(data))
        code, seen, out = run_finish(tmp_path / name, include, maintenance_failed=False)
        assert code == 0, out
        assert bool(seen['notify']) is posted, (name, out)
        if posted:
            assert (seen['notify']['discord_status'], seen['notify']['discord_changes']) == ('successful', True)
    monkeypatch.setenv('ANSIBLE_RUN_LOG', '')           # without the callback: quiet, as before
    code, seen, out = run_finish(tmp_path / 'e', include, maintenance_failed=False)
    assert (code, seen['notify']) == (0, None), out


def test_status_and_log_can_be_set_by_the_caller(tmp_path):
    code, seen, out = run_finish(tmp_path / 'a', dict(RUN, finish_status='warning'), maintenance_failed=False)
    assert code == 0, out
    assert seen['log_mariadb']['log_status'] == 'warning'
    # a report-only VM retire: nothing posted, nothing logged; an applied one posts its success
    retire = {'finish_what': 'VM retire', 'finish_host': 'myvm', 'finish_operation': 'Retire'}
    code, seen, out = run_finish(tmp_path / 'b', dict(retire, finish_notify=False, finish_log=False),
                                 maintenance_failed=False)
    assert (code, seen) == (0, {'notify': None, 'log_mariadb': None}), out
    code, seen, out = run_finish(tmp_path / 'c', dict(retire, finish_notify=True, finish_log=True),
                                 maintenance_failed=False)
    assert (seen['notify']['discord_status'], seen['notify']['discord_author']) == ('successful', 'myvm'), out
    assert seen['log_mariadb']['log_hostname'] == 'myvm'


def test_every_caller_says_what_failed():
    """And says it on every way out: the finish is in an always:, or in a last play that reports on the plays before it."""
    callers, using = [], [path for path in sorted(ROOT.glob('*.yaml')) if FINISH in path.read_text()]
    for path in using:
        plays = yaml.safe_load(path.read_text())
        for number, play in enumerate(plays):
            own_play = 0 < number == len(plays) - 1
            for block in play.get('tasks') or []:
                for task in (block.get('always') or []) + ([block] if own_play else []):
                    if task.get('ansible.builtin.include_tasks') == FINISH:
                        callers.append(path.name)
                        assert task['vars']['finish_what'], path.name
                        assert 'when' not in task, path.name + ': a skipped finish hides a failed run'
    assert using and sorted(set(callers)) == [path.name for path in using]

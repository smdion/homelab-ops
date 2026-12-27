"""tasks/common/deploy_finish.yaml: what a config deploy posts and logs, and that it fails after a failed deploy.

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

ROOT = Path(__file__).resolve().parents[1]
STUBS = {
    'notify.yaml': ['discord_name', 'discord_operation', 'discord_status', 'discord_color', 'discord_url',
                    'discord_author', 'discord_fields'],
    'log_mariadb.yaml': ['log_table', 'log_hostname', 'log_application', 'log_type', 'log_subtype', 'log_status'],
}
VARS = {
    'maintenance_name': 'SWAG', 'maintenance_type': 'Servers', 'maintenance_subtype': 'Config',
    'semaphore_ext_url': 'https://semaphore.example', 'controller_fqdn': 'ansible.example',
    'discord_color_failure': 'red', 'discord_color_success': 'green', '_deploy_detail': 'Files: 2 changed',
}


def run_finish(tmp_path, tasks, **play_vars):
    """Run a list of finish tasks; returns (exit code, {'notify': vars or None, 'log_mariadb': vars}, output)."""
    local = Path(sys.executable).parent / 'ansible-playbook'
    playbook_bin = str(local) if local.exists() else shutil.which('ansible-playbook')
    if not playbook_bin:
        pytest.skip('ansible-playbook not installed')
    common = tmp_path / 'tasks' / 'common'
    common.mkdir(parents=True)
    shutil.copy(ROOT / 'tasks' / 'common' / 'deploy_finish.yaml', common)
    for name, wanted in STUBS.items():
        out = tmp_path / (name.split('.')[0] + '.json')
        content = '{{ {' + ', '.join("'%s': %s" % (v, v) for v in wanted) + '} | to_json }}'
        (common / name).write_text(json.dumps([
            {'name': 'Record', 'ansible.builtin.copy': {'content': content, 'dest': str(out), 'mode': '0600'}}]))
    (tmp_path / 'play.yaml').write_text(json.dumps([{
        'name': 'finish test', 'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
        'vars': dict(VARS, ansible_python_interpreter=sys.executable, **play_vars), 'tasks': tasks}]))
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


def _include(**include_vars):
    return [{'name': 'Finish', 'ansible.builtin.include_tasks': 'tasks/common/deploy_finish.yaml',
             'vars': dict({'finish_what': 'SWAG config deploy'}, **include_vars)}]


def test_success_is_posted_and_logged(tmp_path):
    code, seen, out = run_finish(tmp_path, _include(), deploy_failed=False)
    assert code == 0, out
    assert seen['notify'] == {
        'discord_name': 'SWAG', 'discord_operation': 'Deploy', 'discord_status': 'successful', 'discord_color': 'green',
        'discord_url': 'https://semaphore.example', 'discord_author': 'ansible.example',
        'discord_fields': [{'name': '✅ Deploy', 'value': 'Files: 2 changed', 'inline': True}]}
    assert seen['log_mariadb'] == {
        'log_table': 'maintenance', 'log_hostname': 'ansible.example', 'log_application': 'SWAG', 'log_type': 'Servers',
        'log_subtype': 'Config', 'log_status': 'success'}


@pytest.mark.parametrize('quiet', [False, True])
def test_failure_is_always_posted_logged_and_fails_the_play(tmp_path, quiet):
    code, seen, out = run_finish(tmp_path, _include(**({'finish_notify': False} if quiet else {})), deploy_failed=True)
    assert code != 0
    assert 'SWAG config deploy failed — see notification for details' in out
    assert (seen['notify']['discord_status'], seen['notify']['discord_color']) == ('failed', 'red')
    assert seen['notify']['discord_fields'][0]['name'] == '❌ Deploy'
    assert seen['log_mariadb']['log_status'] == 'failed'


def test_quiet_success_is_logged_but_not_posted(tmp_path):
    code, seen, out = run_finish(tmp_path, _include(finish_notify=False), deploy_failed=False)
    assert code == 0, out
    assert seen['notify'] is None
    assert seen['log_mariadb']['log_status'] == 'success'


def test_every_caller_says_what_failed():
    callers = []
    for path in sorted(ROOT.glob('*.yaml')):
        if 'tasks/common/deploy_finish.yaml' not in path.read_text():
            continue
        for play in yaml.safe_load(path.read_text()):
            for block in play.get('tasks') or []:
                for task in block.get('always') or []:
                    if task.get('ansible.builtin.include_tasks') == 'tasks/common/deploy_finish.yaml':
                        callers.append(path.name)
                        assert task['vars']['finish_what'], path.name
                        assert 'when' not in task, path.name + ': a skipped finish hides a failed deploy'
    assert len(callers) == 5, callers

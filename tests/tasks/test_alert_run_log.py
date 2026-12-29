"""What an alert says about its own run: callback_plugins/change_log.py records, tasks/common/notify.yaml reads,
filter_plugins/run_log.py words it. Run by ansible-playbook; the alert's fields are read from the fact notify.yaml sets.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHANGE = {'name': 'Write the policy', 'ansible.builtin.command': 'true', 'changed_when': True}


def alert(number, status='failed', **extra):
    """Send alert ``number`` and save its fields."""
    return [{'name': 'Alert', 'ansible.builtin.include_tasks': 'tasks/common/notify.yaml',
             'vars': dict({'discord_name': 'Hosts', 'discord_operation': 'Setup', 'discord_status': status,
                           'discord_color': 1}, **extra)},
            {'name': 'Save', 'changed_when': False,
             'ansible.builtin.copy': {'content': '{{ _notify_fields | to_json }}', 'mode': '0600',
                                      'dest': '{{ playbook_dir }}/fields%d.json' % number}}]


def run(tmp_path, tasks, **play_vars):
    """Run the tasks with the callback on; returns the fields of each alert as {name: value}."""
    local = Path(sys.executable).parent / 'ansible-playbook'
    playbook_bin = str(local) if local.exists() else shutil.which('ansible-playbook')
    if not playbook_bin:
        pytest.skip('ansible-playbook not installed')
    (tmp_path / 'tasks' / 'common').mkdir(parents=True)
    notify = (ROOT / 'tasks/common/notify.yaml').read_text()
    # The DB row needs a collection and a database; everything up to it is run as it is.
    (tmp_path / 'tasks/common/notify.yaml').write_text(notify.split('# --- Alert log (')[0])
    (tmp_path / 'play.yaml').write_text(json.dumps([{
        'name': 'alert test', 'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
        'vars': dict({'ansible_python_interpreter': sys.executable, '_no_log': False}, **play_vars), 'tasks': tasks}]))
    env = dict(os.environ, ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_NOCOLOR='1', TMPDIR=str(tmp_path),
               ANSIBLE_CALLBACK_PLUGINS=str(ROOT / 'callback_plugins'), ANSIBLE_CALLBACKS_ENABLED='change_log',
               ANSIBLE_FILTER_PLUGINS=str(ROOT / 'filter_plugins'))
    env.pop('ANSIBLE_CONFIG', None)
    proc = subprocess.run([playbook_bin, '-i', 'localhost,', str(tmp_path / 'play.yaml')], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return [{f['name']: f['value'] for f in json.loads(p.read_text())} for p in sorted(tmp_path.glob('fields*.json'))]


def fails(task, then):
    return {'name': 'Work', 'block': [task], 'rescue': then}


def test_a_failed_alert_names_the_step_and_the_error_and_the_next_one_starts_fresh(tmp_path):
    task = {'name': 'Copy the file', 'ansible.builtin.shell': 'echo "disk is full" >&2; exit 3'}
    first, second = run(tmp_path, [fails(task, alert(1) + alert(2))])
    assert first == {'🛑 What failed': '**Copy the file**: exit code 3: disk is full'}
    assert second == {}


def test_failed_loop_items_are_named(tmp_path):
    task = {'name': 'Dump', 'ansible.builtin.fail': {'msg': 'no answer from {{ item }}'},
            'loop': ['a', 'b', 'c'], 'when': 'item != "b"'}
    fields, = run(tmp_path, [fails(task, alert(1))])
    assert fields == {'🛑 What failed': '**Dump**: a: no answer from a; c: no answer from c'}


def test_secrets_stay_out(tmp_path):
    hidden = {'name': 'Log in', 'ansible.builtin.fail': {'msg': 'hunter2 is wrong'}, 'no_log': True}
    shown = {'name': 'Fetch', 'ansible.builtin.fail': {
        'msg': 'GET https://me:hunter2@host/?token=hunter2 Authorization: Bearer hunter2 failed'}}
    first, second = run(tmp_path, [fails(hidden, alert(1)), fails(shown, alert(2))])
    assert 'password or key' in first['🛑 What failed'] and '**Log in**' in first['🛑 What failed']
    assert '**Fetch**' in second['🛑 What failed'] and 'hunter2' not in json.dumps([first, second])


def test_ignored_failures_and_successes_say_nothing(tmp_path):
    ignored = {'name': 'Try', 'ansible.builtin.fail': {'msg': 'no matter'}, 'ignore_errors': True}
    first, second = run(tmp_path, [ignored] + alert(1) + [fails(dict(ignored, ignore_errors=False),
                                                                alert(2, status='successful'))])
    assert (first, second) == ({}, {})


def test_an_error_the_alert_already_gives_is_not_repeated(tmp_path):
    task = {'name': 'Pull', 'ansible.builtin.fail': {'msg': 'image not found'}}
    fields, = run(tmp_path, [fails(task, alert(1, discord_detail='image not found'))])
    assert fields == {'🛑 What failed': '**Pull**'}


def test_the_changes_are_listed_on_request(tmp_path):
    loop = {'name': 'Install', 'ansible.builtin.command': 'true', 'changed_when': True, 'loop': ['x', 'y']}
    asked = {'discord_changes': True}
    first, second, third = run(tmp_path, [CHANGE, loop] + alert(1, 'successful', **asked)
                               + alert(2, 'successful', **asked) + [CHANGE] + alert(3, 'successful'))
    assert first == {'What changed (2)': '• Write the policy\n• Install: x, y'}
    assert second == {'What changed': 'Nothing, everything was already as defined'}
    assert third == {}


def test_a_failed_run_says_what_it_changed_before(tmp_path):
    fields, = run(tmp_path, [CHANGE, fails({'name': 'Stop', 'ansible.builtin.fail': {'msg': 'no'}},
                                           alert(1, discord_changes=True))])
    assert fields == {'🛑 What failed': '**Stop**: no', 'Changed before it stopped (1)': '• Write the policy'}


def test_an_alert_about_something_else_leaves_the_record_for_the_last_one(tmp_path):
    """maintain_health.yaml: false in the play's vars, true on the alert about the run itself."""
    task = {'name': 'Ask the database', 'ansible.builtin.fail': {'msg': 'timeout'}}
    first, second = run(tmp_path, [fails(task, alert(1) + alert(2, discord_run_log=True))], discord_run_log=False)
    assert first == {}
    assert second == {'🛑 What failed': '**Ask the database**: timeout'}


def test_one_failed_item_of_several_gets_its_own_reason(tmp_path):
    """group_vars last_failure, used by the backup loops: each item keeps the error of its own step."""
    last_failure = yaml.safe_load((ROOT / 'group_vars/all/00_main.yaml').read_text())['last_failure']

    def item(n, msg):
        note = {'name': 'Note', 'ansible.builtin.set_fact': {'r%d' % n: '{{ last_failure }}'}}
        return fails({'name': 'Dump', 'ansible.builtin.fail': {'msg': msg}}, [note])

    before = {'name': 'Note', 'ansible.builtin.set_fact': {'r0': '{{ last_failure }}'}}
    fields, = run(tmp_path, [before, item(1, 'disk full'), item(2, 'no route')] + alert(
        1, 'successful', discord_fields=[{'name': 'r', 'value': '[{{ r0 }}|{{ r1 }}|{{ r2 }}]'}]), last_failure=last_failure)
    assert fields == {'r': '[|disk full|no route]'}


@pytest.mark.parametrize('extra', [{}, {'discord_run_log': False}])
def test_an_alert_in_between_keeps_the_changes_for_the_last_alert(tmp_path, extra):
    """The Guacamole sync's orphan warning swallowed the list of new connections (2026-12-29)."""
    first, second, third = run(tmp_path, [CHANGE] + alert(1, 'warning', **extra)
                               + alert(2, 'successful', discord_changes=True) + alert(3, 'successful', discord_changes=True))
    assert first == {}
    assert second == {'What changed (1)': '• Write the policy'}
    assert third == {'What changed': 'Nothing, everything was already as defined'}


@pytest.mark.parametrize('action,counted', [('ansible.mariadb.mariadb_query', False),
                                            ('community.general.discord', False), ('ansible.builtin.uri', True)])
def test_a_logged_row_or_a_sent_alert_is_not_a_change(monkeypatch, action, counted):
    spec = importlib.util.spec_from_file_location('change_log', ROOT / 'callback_plugins/change_log.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    callback = module.CallbackModule()
    task = SimpleNamespace(action=action, _uuid='1', get_name=lambda: 'Log it')
    callback.v2_runner_on_ok(SimpleNamespace(_task=task, _result={'changed': True},
                                             _host=SimpleNamespace(get_name=lambda: 'h')))
    assert callback._run.get('h', {}).get('changes', []) == (['Log it'] if counted else [])


def test_fields_given_as_text_still_work(tmp_path):
    fields, = run(tmp_path, alert(1, 'successful', discord_fields=[{'name': 'Host', 'value': 'core'}]))
    assert fields == {'Host': 'core'}

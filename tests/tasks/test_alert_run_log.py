"""What an alert says about its own run: callback_plugins/change_log.py records, tasks/common/notify.yaml reads,
filter_plugins/run_log.py words it. Run by ansible-playbook; the alert's fields are read from the fact notify.yaml sets.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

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


def test_fields_given_as_text_still_work(tmp_path):
    fields, = run(tmp_path, alert(1, 'successful', discord_fields=[{'name': 'Host', 'value': 'core'}]))
    assert fields == {'Host': 'core'}

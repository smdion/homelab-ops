"""A logging database that is down does not end a run that takes its hosts one at a time (log_db_continue).

Runs the real tasks/common/log_mariadb.yaml, clear_attention.yaml and log_db_down.yaml with ansible-playbook on three
local hosts with serial: 1, and then the real last play of deploy_stacks.yaml / update_systems.yaml. Only the database
module is a stand-in: it fails or succeeds as the case says, and writes down each call.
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
PLAYBOOKS = ['deploy_stacks.yaml', 'update_systems.yaml']
TRIES = 3   # retries: 2 below, plus the first try
LOG = {'ansible.builtin.include_tasks': 'tasks/common/log_mariadb.yaml',
       'vars': {'log_table': 'maintenance', 'log_application': 'Docker', 'log_hostname': '{{ inventory_hostname }}',
                'log_type': 'Servers', 'log_subtype': 'Deploy', 'log_status': 'success'}}
CLEAR = {'ansible.builtin.include_tasks': 'tasks/common/clear_attention.yaml',
         'vars': {'_ca_table': 'updates', '_ca_application': 'Docker', '_ca_hosts': ['{{ inventory_hostname }}']}}

MODULE = '''
import os
from ansible.module_utils.basic import AnsibleModule
module = AnsibleModule(argument_spec={k: {'type': 'raw'} for k in (
    'login_host', 'login_port', 'login_user', 'login_password', 'login_db', 'query', 'positional_args')})
with open(os.path.join(%r, 'calls'), 'a') as f:
    f.write(module.params['query'].split()[0] + chr(10))
if %r:
    module.fail_json(msg='database is down')
module.exit_json(changed=False, query_result=[[]])
'''


def _last_play(playbook):
    return yaml.safe_load((ROOT / playbook).read_text())[-1]


def _run(tmp_path, playbook, steps, down, **play_vars):
    binary = Path(sys.executable).parent / 'ansible-playbook'
    binary = str(binary) if binary.exists() else shutil.which('ansible-playbook')
    if not binary:
        pytest.skip('ansible-playbook not installed')
    modules = tmp_path / 'collections/ansible_collections/ansible/mariadb/plugins/modules'
    modules.mkdir(parents=True)
    (modules / 'mariadb_query.py').write_text(MODULE % (str(tmp_path), down))
    common = tmp_path / 'tasks/common'
    common.mkdir(parents=True)
    for name in ('log_mariadb.yaml', 'clear_attention.yaml', 'log_db_down.yaml', 'probe_logging_db.yaml',
                 'log_run_context.yaml'):
        text = (ROOT / 'tasks/common' / name).read_text()
        for wait in ('retries: 40', 'retries: 5'):
            text = text.replace(wait, 'retries: 2')
        (common / name).write_text(text.replace('delay: 10', 'delay: 0').replace('delay: 5', 'delay: 0'))
    db = {'vault_logging_db_%s' % k: 'x' for k in ('host', 'port', 'user', 'password', 'name')}
    shared = {'hosts_variable': 'all', '_no_log': False, 'update_type': 'Servers', 'update_subtype': 'OS', **db}
    # -e values would win over the skip_db fact, so the shared values come from the inventory, as in the real runs
    (tmp_path / 'inventory.yaml').write_text(json.dumps({'all': {
        'hosts': {h: {} for h in ('h1', 'h2', 'h3')},
        'vars': {'ansible_connection': 'local', 'ansible_python_interpreter': sys.executable, **shared}}}))
    (tmp_path / 'play.yaml').write_text(json.dumps([
        {'name': 'Work', 'hosts': 'all', 'gather_facts': False, 'serial': 1, 'vars': play_vars, 'tasks': [
            *steps, {'name': 'Work done', 'ansible.builtin.debug': {'msg': 'DONE {{ inventory_hostname }}'}}]},
        {**_last_play(playbook), 'hosts': 'all'}]))
    env = dict(os.environ, ANSIBLE_COLLECTIONS_PATH=str(tmp_path / 'collections'), ANSIBLE_NOCOLOR='1',
               ANSIBLE_RETRY_FILES_ENABLED='false')
    env.pop('ANSIBLE_CONFIG', None)
    proc = subprocess.run([binary, '-i', 'inventory.yaml', 'play.yaml'], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    out = proc.stdout + proc.stderr
    calls = (tmp_path / 'calls').read_text().split() if (tmp_path / 'calls').exists() else []
    return proc.returncode, [h for h in ('h1', 'h2', 'h3') if 'DONE ' + h in out], calls, out


@pytest.mark.parametrize('playbook', PLAYBOOKS)
def test_the_later_hosts_go_on_and_the_run_fails_at_the_end(tmp_path, playbook):
    rc, done, calls, out = _run(tmp_path, playbook, [LOG], down=True, log_db_continue=True)
    assert done == ['h1', 'h2', 'h3'], out
    assert calls == ['INSERT'] * TRIES, 'only the first host waits for the database'
    assert rc != 0 and 'nothing was logged from here on: h1: maintenance row Docker' in out, out


def test_clearing_an_item_goes_on_too(tmp_path):
    rc, done, calls, out = _run(tmp_path, 'update_systems.yaml', [CLEAR, LOG], down=True, log_db_continue=True)
    assert done == ['h1', 'h2', 'h3'], out
    assert calls == ['SELECT'] * TRIES, 'no write is tried after the read failed, and no later host waits'
    assert rc != 0 and 'h1: clearing Docker on Needs Attention' in out, out


def test_a_database_that_answers_changes_nothing(tmp_path):
    rc, done, calls, out = _run(tmp_path, 'deploy_stacks.yaml', [LOG, CLEAR], down=False, log_db_continue=True)
    assert rc == 0 and done == ['h1', 'h2', 'h3'], out
    assert calls == ['INSERT', 'SELECT'] * 3


def test_other_playbooks_still_fail_on_the_spot(tmp_path):
    rc, done, _, out = _run(tmp_path, 'deploy_stacks.yaml', [LOG], down=True)
    assert rc != 0 and done == [], out


START = [{'ansible.builtin.include_tasks': 'tasks/common/probe_logging_db.yaml'},
         {'ansible.builtin.include_tasks': 'tasks/common/log_run_context.yaml',
          'vars': {'log_playbook': 'x.yaml', 'log_hostname': '{{ inventory_hostname }}', 'log_run_vars': ''}}]
WORK = {'name': 'The work', 'ansible.builtin.debug': {'msg': 'WORKED {{ inventory_hostname }}'}}


def test_a_run_starts_without_the_database_but_a_missing_result_fails_it(tmp_path):
    """Roadmap G4. Until 2026-12 the first log row (playbook_runs) held the run up for 7 minutes and then ended it."""
    rc, done, calls, out = _run(tmp_path, 'deploy_stacks.yaml', [*START, WORK, LOG], down=True)
    assert 'WORKED h1' in out and 'WARNING: no answer from the logging database' in out, out
    assert calls == ['SELECT'] * TRIES + ['INSERT'] * TRIES, 'the start asks; only the result is tried again'
    assert rc != 0 and done == [], out


def test_one_host_at_a_time_works_through_all_hosts(tmp_path):
    rc, done, calls, out = _run(tmp_path, 'update_systems.yaml', [*START, WORK, LOG], down=True, log_db_continue=True)
    assert done == ['h1', 'h2', 'h3'] and calls == ['SELECT'] * TRIES, out
    assert rc != 0 and 'h1: no answer at the start' in out, out


def test_a_database_that_answers_gets_every_row(tmp_path):
    rc, done, calls, out = _run(tmp_path, 'deploy_stacks.yaml', [*START, WORK, LOG], down=False)
    assert rc == 0 and done == ['h1', 'h2', 'h3'] and calls == ['SELECT', 'INSERT', 'INSERT'] * 3, out
    assert 'WARNING: no answer' not in out


@pytest.mark.parametrize('playbook', PLAYBOOKS)
def test_both_playbooks_opt_in(playbook):
    plays = yaml.safe_load((ROOT / playbook).read_text())
    assert [p['vars']['log_db_continue'] for p in plays if p.get('serial') == 1 and 'log_db_continue' in p.get('vars', {})] == [True]


def test_nobody_opts_in_without_failing_the_run_at_the_end():
    for path in ROOT.glob('*.yaml'):
        text = path.read_text()
        if 'log_db_continue: true' in text:
            assert '_log_db_down' in text, path.name

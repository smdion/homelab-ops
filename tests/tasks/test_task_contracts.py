"""Input contracts of the five most-included task files (remediation #22, #29).

Each file starts with an ansible.builtin.assert on the vars its header documents. Here the assert's own `that:` list
is rendered with Jinja for each case (like tests/static/test_dozzle_sync_floor.py). The last tests run each file's real
assert tasks with ansible-playbook in check mode: a broken include fails the play there too, instead of skipping.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import jinja2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]

_ENV = jinja2.Environment()
_ENV.filters['bool'] = lambda v: v if isinstance(v, bool) else str(v).lower() in ('1', 'true', 'yes', 'on')
_ENV.tests['match'] = lambda v, pattern: re.match(pattern, str(v)) is not None


def _tasks(rel):
    return yaml.safe_load((ROOT / rel).read_text())


def _contract(rel):
    """The file's first task, which must be its input assert."""
    task = _tasks(rel)[0]
    assert 'ansible.builtin.assert' in task, '%s: first task is not the input assert' % rel
    assert task['ansible.builtin.assert'].get('quiet') is True
    assert task['ansible.builtin.assert'].get('fail_msg')
    return task


def _passes(task, **ctx):
    """True when every `that:` condition of the assert holds for ctx (task vars rendered first, like Ansible)."""
    ctx = dict(ctx)
    for key, template in (task.get('vars') or {}).items():
        if isinstance(template, str):
            out = _ENV.from_string(template).render(**ctx).strip()
            ctx[key] = yaml.safe_load(out) if out.startswith('[') else out
        else:
            ctx[key] = template
    that = task['ansible.builtin.assert']['that']
    return all(_ENV.from_string('{{ (%s) | string }}' % cond).render(**ctx) == 'True'
               for cond in (that if isinstance(that, list) else [that]))


def _without(base, key):
    return {k: v for k, v in base.items() if k != key}


# --- log_mariadb: the table allow-list (#22) -----------------------------------------------------------------------

LOG = 'tasks/common/log_mariadb.yaml'
LOG_TABLE = _contract(LOG)
LOG_VARS = next(t for t in _tasks(LOG) if t.get('name') == 'Check the vars the row needs')


def _log_table_ok(**ctx):
    ctx.setdefault('_log_mariadb_tables', LOG_TABLE['vars']['_log_mariadb_tables'])
    return _passes(_without(LOG_TABLE, 'vars'), **ctx)


@pytest.mark.parametrize('table', ['backups', 'updates', 'maintenance', 'docker_sizes'])
def test_known_tables_pass(table):
    assert _log_table_ok(log_table=table)


@pytest.mark.parametrize('table', ['docker_size', 'maintenace', 'health_checks', 'restores', ''])
def test_unknown_table_fails(table):
    assert not _log_table_ok(log_table=table)


def test_missing_table_fails():
    assert not _log_table_ok()


def test_allow_list_matches_the_queries_and_every_caller():
    """Every table the write can target is allowed, every caller uses one of them, and each exists in sql/init.sql."""
    allowed = set(LOG_TABLE['vars']['_log_mariadb_tables'])
    write = next(t for t in _tasks(LOG) if t.get('name') == 'Log to MariaDB')
    queried = set(re.findall(r'INSERT INTO (\w+)', json.dumps(write['vars'])))
    assert queried == allowed
    init = (ROOT / 'sql' / 'init.sql').read_text()
    for table in allowed:
        assert re.search(r'CREATE TABLE IF NOT EXISTS %s \(' % table, init), table
    used = set()
    for path in ROOT.rglob('*.yaml'):
        if 'future' in path.parts or '.git' in path.parts:
            continue
        used.update(re.findall(r'^\s*log_table:\s*["\']?(\w+)', path.read_text(), re.M))
    assert used and used <= allowed, used - allowed


def test_table_check_runs_before_the_write_and_in_check_mode():
    names = [t.get('name') for t in _tasks(LOG)]
    assert names.index(LOG_TABLE['name']) < names.index('Log to MariaDB')
    assert 'when' not in LOG_TABLE


# --- log_mariadb: per-table vars (#29) -----------------------------------------------------------------------------

_WRITE = {'ansible_check_mode': False}
LOG_CASES = {
    'backups': {'log_hostname': 'h', 'log_application': 'a', 'log_file_name': 'f', 'log_file_size': 1,
                'backup_type': 't', 'backup_subtype': 's'},
    'updates': {'log_hostname': 'h', 'log_application': 'a', 'log_version': '1', 'update_type': 't',
                'update_subtype': 's'},
    'maintenance': {'log_hostname': 'h', 'log_application': 'a', 'log_type': 'Local', 'log_subtype': 'Deploy',
                    'log_status': 'success'},
    'docker_sizes': {'log_hostname': 'h'},
}


@pytest.mark.parametrize('table', sorted(LOG_CASES))
def test_complete_row_passes(table):
    assert _passes(LOG_VARS, log_table=table, **_WRITE, **LOG_CASES[table])


@pytest.mark.parametrize('table,missing', [(t, k) for t, case in sorted(LOG_CASES.items()) for k in sorted(case)])
def test_each_required_var(table, missing):
    assert not _passes(LOG_VARS, log_table=table, **_WRITE, **_without(LOG_CASES[table], missing))


def test_row_vars_checked_only_when_the_row_is_written():
    """A caller may pass a value built from a result check mode skipped; the write is skipped there, so is the check."""
    assert LOG_VARS['when'] == next(t for t in _tasks(LOG) if t.get('name') == 'Log to MariaDB')['when']


# --- notify (#29) --------------------------------------------------------------------------------------------------

NOTIFY = _contract('tasks/common/notify.yaml')
NOTIFY_OK = {'discord_name': 'Docker', 'discord_operation': 'Deploy', 'discord_color': 1, 'discord_status': 'failed'}


def test_notify_complete_passes():
    assert _passes(NOTIFY, **NOTIFY_OK)


def test_notify_legacy_title_and_description_pass():
    assert _passes(NOTIFY, discord_title='T', discord_description='D', discord_color=1)


@pytest.mark.parametrize('missing', sorted(NOTIFY_OK))
def test_notify_each_required_var(missing):
    assert not _passes(NOTIFY, **_without(NOTIFY_OK, missing))


def test_notify_check_is_not_guarded():
    assert 'when' not in NOTIFY


# --- resolve_semaphore_task (#29) ----------------------------------------------------------------------------------

SEM = _contract('tasks/common/resolve_semaphore_task.yaml')
SEM_OK = {'vault_semaphore_host_url': 'http://x', 'vault_semaphore_api_token': 't',
          'vault_semaphore_controller_hostname': 'c', 'vault_domain_ext': 'd'}


def test_semaphore_complete_passes():
    assert _passes(SEM, **SEM_OK)
    assert _passes(SEM, semaphore_project_id=3, **SEM_OK)


@pytest.mark.parametrize('missing', sorted(SEM_OK))
def test_semaphore_each_required_var(missing):
    assert not _passes(SEM, **_without(SEM_OK, missing))


def test_semaphore_project_id_must_be_numeric():
    assert not _passes(SEM, semaphore_project_id='one', **SEM_OK)


# --- monitoring_hook (#29) -----------------------------------------------------------------------------------------

HOOK = _contract('tasks/monitoring/monitoring_hook.yaml')
HOOK_OK = {'vm_definitions': {}, 'host_definitions': {}, 'vip_definitions': {}, 'beszel_hub_url': 'http://hub',
           'beszel_alert_defaults': {}}


@pytest.mark.parametrize('prune', [None, True, False, 'true', 'False', 'yes'])
def test_hook_complete_passes(prune):
    ctx = dict(HOOK_OK) if prune is None else dict(HOOK_OK, beszel_hook_prune=prune)
    assert _passes(HOOK, **ctx)


@pytest.mark.parametrize('missing', sorted(HOOK_OK))
def test_hook_each_required_var(missing):
    assert not _passes(HOOK, **_without(HOOK_OK, missing))


def test_hook_rejects_a_non_boolean_prune():
    assert not _passes(HOOK, beszel_hook_prune='sometimes', **HOOK_OK)


# --- resolve_pve_api (#29) -----------------------------------------------------------------------------------------

PVE = _contract('tasks/pve/resolve_pve_api.yaml')
_STANDALONE = {'standalone': True, 'api_host': 'h', 'api_user': 'u', 'api_token_id': 'i', 'api_token_secret': 's'}
PVE_OK = {'pve_definitions': {'node1': {'node_ip': 'x'}, 'node9': dict(_STANDALONE)},
          'vault_pve_api_host': 'h', 'vault_pve_api_user': 'u', 'vault_pve_api_token_id': 'i',
          'vault_pve_api_token_secret': 's', 'pve_template_node': 'n', 'pve_storage': 's', 'pve_api_port': 8006,
          'pve_api_base': 'b', 'pve_api_auth': 'a'}


@pytest.mark.parametrize('target', [None, '', 'auto', 'node1', 'node9', 'unknown'])
def test_pve_complete_passes(target):
    ctx = dict(PVE_OK) if target is None else dict(PVE_OK, _pve_target_node=target)
    assert _passes(PVE, **ctx)


@pytest.mark.parametrize('missing', sorted(PVE_OK))
def test_pve_each_required_var(missing):
    assert not _passes(PVE, **_without(PVE_OK, missing))


@pytest.mark.parametrize('key', ['api_host', 'api_user', 'api_token_id', 'api_token_secret'])
def test_pve_standalone_node_needs_its_credentials(key):
    defs = {'node9': _without(_STANDALONE, key)}
    assert not _passes(PVE, **dict(PVE_OK, pve_definitions=defs))


def test_pve_target_node_must_be_a_string():
    assert not _passes(PVE, _pve_target_node=['node1'], **PVE_OK)


# --- real ansible-playbook runs: the check fails the include, in check mode, before anything is sent or written ------

def _playbook_bin():
    local = Path(sys.executable).parent / 'ansible-playbook'
    return str(local) if local.exists() else shutil.which('ansible-playbook')


def _run(tmp_path, task_file, include_vars):
    """Run the file's leading assert tasks (the contract; the guarded tasks after them need collections this test
    does not install, and their order is checked above) as an include, in check mode."""
    playbook_bin = _playbook_bin()
    if not playbook_bin:
        pytest.skip('ansible-playbook not installed')
    tasks = _tasks(task_file)
    contract = []
    for task in tasks:
        if 'ansible.builtin.assert' not in task:
            break
        contract.append(task)
    (tmp_path / 'contract.yaml').write_text(json.dumps(contract))
    playbook = tmp_path / 'play.yaml'
    playbook.write_text(json.dumps([{
        'name': 'contract test', 'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
        'vars': {'ansible_python_interpreter': sys.executable, '_no_log': False},
        'tasks': [
            {'name': 'Include', 'ansible.builtin.include_tasks': str(tmp_path / 'contract.yaml'), 'vars': include_vars},
            {'name': 'After', 'ansible.builtin.debug': {'msg': 'PLAY_CONTINUED'}},
        ],
    }]))
    env = dict(os.environ, ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
               ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false')
    env.pop('ANSIBLE_CONFIG', None)
    proc = subprocess.run([playbook_bin, '-i', 'localhost,', '--check', str(playbook)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    return proc.returncode, proc.stdout + proc.stderr


def test_notify_without_color_fails_in_check_mode(tmp_path):
    rc, out = _run(tmp_path, 'tasks/common/notify.yaml',
                   {'discord_name': 'Test', 'discord_operation': 'Contract', 'discord_status': 'failed'})
    assert rc != 0, out
    assert 'color missing' in out, out
    assert 'PLAY_CONTINUED' not in out, out


def test_unknown_log_table_fails_in_check_mode(tmp_path):
    rc, out = _run(tmp_path, 'tasks/common/log_mariadb.yaml',
                   {'log_table': 'maintenace', 'log_hostname': 'h', 'log_application': 'a'})
    assert rc != 0, out
    assert 'maintenace is not one of' in out, out


@pytest.mark.parametrize('task_file,ok', [
    ('tasks/common/notify.yaml', NOTIFY_OK),
    ('tasks/common/resolve_semaphore_task.yaml', SEM_OK),
    ('tasks/monitoring/monitoring_hook.yaml', dict(HOOK_OK, beszel_hook_prune=False)),
    ('tasks/pve/resolve_pve_api.yaml', dict(PVE_OK, _pve_target_node='node9')),
])
def test_real_contract_passes_and_fails(tmp_path, task_file, ok):
    rc, out = _run(tmp_path, task_file, ok)
    assert rc == 0 and 'PLAY_CONTINUED' in out, out
    required = sorted(ok)[-1]   # a var each contract requires (notify: discord_status, with no description)
    rc, out = _run(tmp_path, task_file, _without(ok, required))
    assert rc != 0 and 'PLAY_CONTINUED' not in out, (required, out)


def test_real_pve_names_the_missing_standalone_key(tmp_path):
    rc, out = _run(tmp_path, 'tasks/pve/resolve_pve_api.yaml',
                   dict(PVE_OK, pve_definitions={'node9': _without(_STANDALONE, 'api_token_secret')}))
    assert rc != 0, out
    assert 'node9.api_token_secret' in out, out


def test_known_log_table_passes_in_check_mode(tmp_path):
    rc, out = _run(tmp_path, 'tasks/common/log_mariadb.yaml',
                   {'log_table': 'maintenance', 'log_hostname': 'h', 'log_application': 'a'})
    assert rc == 0, out
    assert 'PLAY_CONTINUED' in out, out

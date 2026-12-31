"""A run that matches no machine fails and says so: callback_plugins/no_target.py for the hosts of the plays,
tasks/common/resolve_scope.yaml with filter_plugins/scope.py for a chosen stack or role."""

import configparser
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('scope', ROOT / 'filter_plugins/scope.py')
scope = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scope)

INVENTORY = """[docker_stacks]
one.example.test host_key=one host_stacks='["web", "db"]'
two.example.test host_key=two host_stacks='["web"]'
dev.example.test host_key=dev host_stacks='["code"]'
[docker_run]
nas.example.test host_key=nas host_stacks='[]'
nas2.example.test host_key=nas2 host_stacks='[]'
[empty]
[other]
spare.example.test
[all:vars]
ansible_connection=local
ansible_python_interpreter=%s
""" % sys.executable


def run(tmp_path, plays, *args):
    local = Path(sys.executable).parent / 'ansible-playbook'
    playbook_bin = str(local) if local.exists() else shutil.which('ansible-playbook')
    if not playbook_bin:
        pytest.skip('ansible-playbook not installed')
    (tmp_path / 'tasks').symlink_to(ROOT / 'tasks')      # the task files name their includes from the repo root
    (tmp_path / 'hosts.ini').write_text(INVENTORY)
    (tmp_path / 'play.json').write_text(json.dumps(plays))
    env = dict(os.environ, ANSIBLE_NOCOLOR='1', TMPDIR=str(tmp_path), ANSIBLE_CALLBACK_PLUGINS=str(ROOT / 'callback_plugins'),
               ANSIBLE_CALLBACKS_ENABLED='change_log,no_target', ANSIBLE_FILTER_PLUGINS=str(ROOT / 'filter_plugins'))
    env.pop('ANSIBLE_CONFIG', None)
    proc = subprocess.run([playbook_bin, '-i', 'hosts.ini', 'play.json', *args], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    assert not list(tmp_path.glob('ansible-*-log-*')), 'change_log did not clean up'
    return proc.returncode, ' '.join((proc.stdout + proc.stderr).split())


def play(hosts, **more):
    return dict({'name': 'On ' + hosts, 'hosts': hosts, 'gather_facts': False,
                 'tasks': [{'name': 'Work', 'ansible.builtin.debug': {'msg': 'worked'}}]}, **more)


LOCAL, CHOSEN, FIXED = play('localhost'), play('{{ target }}'), play('docker_stacks')


@pytest.mark.parametrize('plays, args, says', [
    ([CHOSEN], ['-e', 'target=typo'], "No machine matches 'typo'."),
    ([LOCAL, CHOSEN, CHOSEN], ['-e', 'target=typo'], "No machine matches 'typo'."),
    ([CHOSEN], ['-e', 'target=docker_stacks', '--limit', 'spare*'], "'docker_stacks' within --limit 'spare*'"),
    ([LOCAL, FIXED], ['--limit', 'spare*:localhost'], "'docker_stacks' within --limit 'spare*:localhost'"),
])
def test_a_run_without_its_target_fails(tmp_path, plays, args, says):
    code, out = run(tmp_path, plays, *args)
    assert code == 1 and says in out, out


@pytest.mark.parametrize('plays, args', [
    ([CHOSEN], ['-e', 'target=docker_stacks']),
    ([dict(CHOSEN, serial=1)], ['-e', 'target=docker_stacks', '--limit', 'two*']),
    ([LOCAL, FIXED], ['--limit', 'dev*']),                    # localhost left out by the limit
    ([LOCAL], []),
    ([CHOSEN], ['-e', 'target=localhost']),
    ([LOCAL, play('empty')], []),                             # a fixed group that is empty now
    ([CHOSEN, FIXED], ['-e', 'target=empty']),                # another play did work on machines
])
def test_other_runs_stay_as_they_are(tmp_path, plays, args):
    code, out = run(tmp_path, plays, *args)
    assert code == 0 and 'No machine matches' not in out, out


def _hosts_lines_with_only_host():
    """The hosts: of every play that takes only_host, with this file's inventory in place of the real groups."""
    found = [(p.name, play_['hosts']) for p in sorted(ROOT.glob('*.yaml')) if 'only_host' in p.read_text()
             for play_ in yaml.safe_load(p.read_text()) if 'hosts_variable' in play_.get('hosts', '')]
    assert {name for name, _ in found} == {'update_systems.yaml', 'backup_hosts.yaml'} and len(found) == 5
    return sorted({hosts.replace(':!parked', ':!empty') for _, hosts in found})


@pytest.mark.parametrize('hosts', _hosts_lines_with_only_host())
@pytest.mark.parametrize('chosen, worked', [
    (None, ['one', 'two', 'dev', 'nas', 'nas2']),
    ('two', ['two']),
    ('nas', ['nas']),            # not nas2, whose name starts the same
    ('spare', []),               # a machine, but not one of this job
    ('', []),                    # a field that was filled in and cleared again
])
def test_only_this_machine(tmp_path, hosts, chosen, worked):
    works = play(hosts, tasks=[{'name': 'Work', 'ansible.builtin.debug': {'msg': 'worked on {{ host_key }}.'}}])
    args = [] if chosen is None else ['-e', 'only_host=' + chosen]
    code, out = run(tmp_path, [LOCAL, works], '-e', 'hosts_variable=docker_stacks:docker_run', *args)
    assert [h for h in ('one', 'two', 'dev', 'nas', 'nas2') if 'worked on %s.' % h in out] == worked, out
    assert (code == 0) == bool(worked) and ('No machine matches' in out) != bool(worked), out


@pytest.mark.parametrize('args, worked', [
    (['-e', 'stack=web'], ['one', 'two', 'dev']),             # the machines without the stack are left out by resolve_scope
    (['-e', 'app=sonarr'], ['one', 'two', 'dev']),            # refused there; never "everything on the unRAID servers"
    (['-e', 'role=two', '-e', 'only_host=two'], ['two']),
    (['-e', 'stack=web', '-e', 'only_host=nas'], []),
])
def test_a_backup_of_one_stack_leaves_the_unraid_servers_out(tmp_path, args, worked):
    for number, hosts in enumerate(p['hosts'] for p in yaml.safe_load((ROOT / 'backup_hosts.yaml').read_text())[1:]):
        folder = tmp_path / str(number)
        folder.mkdir()
        works = play(hosts, tasks=[{'name': 'Work', 'ansible.builtin.debug': {'msg': 'worked on {{ host_key }}.'}}])
        code, out = run(folder, [LOCAL, works], '-e', 'hosts_variable=docker_stacks:docker_run', *args)
        assert [h for h in ('one', 'two', 'dev', 'nas', 'nas2') if 'worked on %s.' % h in out] == worked, out
        assert (code == 0) == bool(worked), out


def test_a_failed_run_keeps_its_own_error(tmp_path):
    broken = dict(LOCAL, tasks=[{'name': 'Break', 'ansible.builtin.fail': {'msg': 'broken'}}])
    code, out = run(tmp_path, [broken, CHOSEN], '-e', 'target=typo')
    assert code == 2 and 'No machine matches' not in out, out


def test_it_is_switched_on_and_last():
    config = configparser.ConfigParser()
    config.read(ROOT / 'ansible.cfg')
    assert [p.strip() for p in config['defaults']['callbacks_enabled'].split(',')][-2:] == ['change_log', 'no_target']


# ── a chosen stack or role ──────────────────────────────────────────────────────────────────────────────────────

SCOPED = play('{{ target }}', serial=1, vars={'target': 'docker_stacks'}, tasks=[
    {'name': 'Scope', 'ansible.builtin.include_tasks': str(ROOT / 'tasks/common/resolve_scope.yaml')},
    {'name': 'Work', 'ansible.builtin.debug': {'msg': 'worked on {{ host_key }}'}}])


@pytest.mark.parametrize('args, says', [
    (['-e', 'stack=wbe'], "no machine has stack 'wbe'. There are the stacks: code, db, web."),
    (['-e', 'stack=code', '--limit', 'all:!dev*'], "stack 'code' belongs to dev, and this run leaves that machine out."),
    (['-e', 'role=three'], "no machine has role 'three'. There are the roles: dev, one, two."),
    (['-e', 'role=two', '-e', 'stack=db'], "no machine has stack 'db' and role 'two'."),
])
def test_a_choice_that_fits_no_machine_fails_once(tmp_path, args, says):
    code, out = run(tmp_path, [SCOPED], *args)
    assert code != 0 and says in out and 'worked on' not in out, out


@pytest.mark.parametrize('args, worked', [
    ([], ['one', 'two', 'dev']),
    (['-e', 'stack=web'], ['one', 'two']),
    (['-e', 'stack=code'], ['dev']),
    (['-e', 'role=two'], ['two']),
])
def test_a_choice_that_fits_works_there_only(tmp_path, args, worked):
    code, out = run(tmp_path, [SCOPED], *args)
    assert code == 0 and [h for h in ('one', 'two', 'dev') if 'worked on ' + h in out] == worked, out


APPS = json.dumps({'app_definitions': {'site': {'stack': 'web'}, 'sonarr': {}}})


@pytest.mark.parametrize('args, says', [
    (['-e', 'stack='], 'stack was given without a value'),
    (['-e', 'app=sonarr'], 'sonarr is not in a Docker stack, so this job cannot do it alone'),
    (['-e', 'target=docker_run', '-e', 'stack=web'], 'this job does all containers of nas, it cannot do one stack'),
])
def test_a_choice_that_would_be_ignored_is_refused(tmp_path, args, says):
    code, out = run(tmp_path, [SCOPED], '-e', APPS, *args)
    assert code != 0 and says in out and 'worked on' not in out, out


def test_an_app_means_its_stack(tmp_path):
    code, out = run(tmp_path, [SCOPED], '-e', APPS, '-e', 'app=site')
    assert code == 0 and 'worked on one' in out and 'worked on two' in out and 'worked on dev' not in out, out


# ── one stack or one unRAID container in the Docker update ──────────────────────────────────────────────────────

UPDATE = play('docker_run:docker_stacks', serial=1, vars={
    '_version_scope': "{{ scope | default('docker') }}",
    '_update_engine': "{{ ['docker_stacks', 'docker_run'] | intersect(group_names) | first }}",
    'unraid_update_containers': {'nas': ['sonarr', 'plex'], 'nas2': ['plex']},
}, pre_tasks=[{'name': 'Choose', 'ansible.builtin.include_tasks': str(ROOT / 'tasks/update/docker_choice.yaml'),
               'when': 'stack is defined or unraid_container is defined'}],
    tasks=[{'name': 'Work', 'ansible.builtin.debug': {'msg': 'worked on {{ host_key }}.'}}])


@pytest.mark.parametrize('args, worked', [
    ([], ['nas', 'nas2', 'one', 'two', 'dev']),
    (['-e', 'stack=web'], ['one', 'two']),
    (['-e', 'unraid_container=sonarr'], ['nas']),
    (['-e', 'unraid_container=plex'], ['nas', 'nas2']),
    (['-e', 'stack=db', '-e', 'unraid_container=sonarr'], ['nas', 'one']),
])
def test_the_docker_update_keeps_only_the_hosts_with_the_choice(tmp_path, args, worked):
    code, out = run(tmp_path, [UPDATE], *args)
    assert code == 0, out
    assert [h for h in ('nas', 'nas2', 'one', 'two', 'dev') if 'worked on %s.' % h in out] == worked, out


@pytest.mark.parametrize('args, says', [
    (['-e', 'stack=wbe'], "no machine has stack 'wbe'"),
    (['-e', 'stack=code', '--limit', 'all:!dev*'], "stack 'code' belongs to dev, and this run leaves that machine out"),
    (['-e', 'stack=code', '--limit', 'nas*'], 'It covers: no machine with Docker stacks.'),
    (['-e', 'unraid_container=semaphore'], "no unRAID server has a container 'semaphore' that this job may update"),
    (['-e', 'unraid_container=sonarr', '--limit', 'all:!nas.*'], "container 'sonarr' runs on nas, and this run leaves"),
    (['-e', 'stack=web', '-e', 'unraid_container=typo'], "no unRAID server has a container 'typo'"),
    (['-e', 'unraid_container='], 'unraid_container was given without a value'),
    (['-e', 'stack=web', '-e', 'scope=os'], 'can only be chosen for the Docker update'),
])
def test_the_docker_update_refuses_a_choice_it_cannot_make(tmp_path, args, says):
    code, out = run(tmp_path, [UPDATE], *args)
    assert code != 0 and says in out and 'worked on' not in out, out


def test_a_host_outside_docker_stacks_is_never_left_out():
    """A test VM takes the chosen role over; an unRAID host has no stacks."""
    assert scope.scope_miss(['test-vm'], {'test-vm': {}}, [], role='core') == ''

"""dry_run=yes, the "Dry run" field of every form, is a run with --check: nothing is changed, whatever the playbook.

The real ansible-playbook runs with this repo's ansible.cfg, inventory plugin and callback.
"""

import configparser
import json
import os
import shutil
import subprocess
import sys

import pytest
from test_inventory_plugin import MODEL, PASSWORD, ROOT, SECRETS, write

PLAYS = [{'name': 'Play %d' % n, 'hosts': 'localhost', 'gather_facts': False, 'tasks': [
    {'name': 'Write', 'ansible.builtin.copy': {'content': 'x', 'dest': '{{ playbook_dir }}/written%d' % n, 'mode': '0600'}},
    {'name': 'Command', 'ansible.builtin.command': {'argv': ['touch', '{{ playbook_dir }}/touched%d' % n]}},
    {'name': 'Say', 'ansible.builtin.debug': {'msg': 'check mode is {{ ansible_check_mode }}'}}]} for n in (1, 2)]


@pytest.fixture
def run(tmp_path):
    if not shutil.which('ansible-playbook'):
        pytest.skip('ansible-playbook not installed')
    for name in ('filter_plugins', 'inventory_plugins', 'callback_plugins'):
        shutil.copytree(ROOT / name, tmp_path / name)
    shutil.copy(ROOT / 'ansible.cfg', tmp_path)
    (tmp_path / 'vars/definitions').mkdir(parents=True)
    (tmp_path / 'inventory.yaml').write_text('---\nplugin: homelab_definitions\n')
    (tmp_path / 'hosts.ini').write_text('localhost ansible_connection=local\n')
    (tmp_path / 'password').write_text(PASSWORD)
    (tmp_path / 'play.json').write_text(json.dumps(PLAYS))
    write(tmp_path, MODEL, SECRETS)

    def start(*args, inventory='inventory.yaml'):
        env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
        proc = subprocess.run(['ansible-playbook', '-i', inventory, 'play.json', '--vault-password-file', 'password',
                               '-e', 'ansible_python_interpreter=' + sys.executable, *args],
                              cwd=tmp_path, env=dict(env, ANSIBLE_NOCOLOR='1', TMPDIR=str(tmp_path)), capture_output=True,
                              text=True, timeout=120, check=False)
        changed = sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(('written', 'touched')))
        assert not list(tmp_path.glob('ansible-*-log-*')), 'change_log did not clean up'
        return proc.returncode, changed, ' '.join((proc.stdout + proc.stderr).split())
    return start


ALL = ['touched1', 'touched2', 'written1', 'written2']


@pytest.mark.parametrize('args, changed', [
    (['-e', 'dry_run=yes'], []),
    (['-e', '{"vm_name": "x", "dry_run": "yes"}'], []),      # as Semaphore passes a form
    (['--check'], []),
    (['--check', '-e', 'dry_run=no'], []),                   # Semaphore's own box is ticked: the careful one wins
    (['-e', 'dry_run=no'], ALL),
    ([], ALL),
])
def test_yes_is_check_mode_in_every_play(run, args, changed):
    code, found, out = run(*args)
    assert (code, found) == (0, changed), out
    assert out.count('check mode is %s' % (not changed)) == 2, out


@pytest.mark.parametrize('args, inventory, why', [
    (['-e', 'dry_run=yes'], 'hosts.ini', 'did not switch the dry run on'),
    (['-e', 'dry_run=true'], 'inventory.yaml', 'can only be yes or no'),
    (['-e', '{"dry_run": true}'], 'inventory.yaml', 'can only be yes or no'),
    (['-e', 'dry_run='], 'inventory.yaml', 'can only be yes or no'),
])
def test_a_dry_run_that_would_be_a_real_one_stops_first(run, args, inventory, why):
    code, changed, out = run(*args, inventory=inventory)
    assert (code, changed) == (1, []) and why in out and 'Play 1' not in out, out


def test_another_inventory_still_works_without_the_field(run):
    assert run(inventory='hosts.ini')[:2] == (0, ALL)
    assert run('--check', '-e', 'dry_run=yes', inventory='hosts.ini')[0] == 0


def test_the_callback_is_switched_on():
    config = configparser.ConfigParser()
    config.read(ROOT / 'ansible.cfg')
    assert 'dry_run' in [p.strip() for p in config['defaults']['callbacks_enabled'].split(',')]

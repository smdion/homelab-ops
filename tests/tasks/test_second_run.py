"""tasks/host/second_run.yaml: a second setup of a host must change nothing (apply_role.yaml -e second_run=yes).

The real task file runs against localhost; only the setup itself (tasks/host/configure_host.yaml) is a stand-in.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK_BIN = shutil.which('ansible-playbook')

PLAY = """
- hosts: localhost
  connection: local
  gather_facts: false
  handlers:
    - name: Restart it
      ansible.builtin.command: 'true'
  tasks:
    - ansible.builtin.include_tasks: tasks/host/configure_host.yaml
    - ansible.builtin.include_tasks: tasks/host/second_run.yaml
"""
SETTLES = """
- name: Write a file
  ansible.builtin.copy:
    content: same
    dest: '{{ playbook_dir }}/out'
    mode: '0600'
  notify: Restart it
"""
NEVER_SETTLES = SETTLES + """
- name: Always says changed
  ansible.builtin.command: 'true'
  changed_when: true
"""


@pytest.mark.skipif(PLAYBOOK_BIN is None, reason='ansible-playbook not installed')
@pytest.mark.parametrize('setup, ok, says', [
    (SETTLES, True, 'A second run changes nothing.'),
    (NEVER_SETTLES, False, 'Changed again in a second run: Always says changed"'),
])
def test_only_a_step_that_changes_something_again_fails(tmp_path, setup, ok, says):
    (tmp_path / 'tasks/host').mkdir(parents=True)
    shutil.copy(ROOT / 'tasks/host/second_run.yaml', tmp_path / 'tasks/host')
    (tmp_path / 'tasks/host/configure_host.yaml').write_text(setup)
    (tmp_path / 'play.yaml').write_text(PLAY)
    env = dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_CALLBACK_PLUGINS=str(ROOT / 'callback_plugins'),
               ANSIBLE_CALLBACKS_ENABLED='change_log')
    env.pop('ANSIBLE_CONFIG', None)
    proc = subprocess.run([PLAYBOOK_BIN, '-i', 'localhost,', 'play.yaml'], cwd=tmp_path, env=env, capture_output=True,
                          text=True, timeout=120, check=False)
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr
    assert says in proc.stdout

"""maintain_health.yaml CHECK 9, 10 and 11 (disk, memory, CPU) run only where Beszel does not cover them.

The real `when:` lines, the real play variable and the real group_vars values run in ansible-playbook against three
hosts: one with a Beszel agent, one without, and an unRAID host with an agent (Beszel does not see its array).
"""

import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CHECKS = {'09_disk_space.yaml': 'disk_space', '10_memory.yaml': 'memory', '11_cpu_load.yaml': 'cpu_load'}


def _group_var(name):
    return yaml.safe_load((ROOT / 'group_vars' / name).read_text())['health_left_to_beszel']


def test_who_runs_the_disk_memory_and_cpu_checks(tmp_path):
    play = next(p for p in yaml.safe_load((ROOT / 'maintain_health.yaml').read_text())
                if p.get('hosts') == 'health_check:!parked')
    tasks = []
    for task in play['tasks']:
        name = Path(str(task.get('ansible.builtin.include_tasks', ''))).name
        if name in CHECKS:
            tasks.append({'name': CHECKS[name], 'when': task['when'],
                          'ansible.builtin.debug': {'msg': 'RAN {{ inventory_hostname }} ' + CHECKS[name]}})
    assert [t['name'] for t in tasks] == list(CHECKS.values())

    (tmp_path / 'inventory.yaml').write_text(yaml.safe_dump({'all': {
        'vars': {'ansible_connection': 'local', 'health_left_to_beszel': _group_var('all/40_health.yaml')},
        'hosts': {'agent.lan': {}, 'bare.lan': {}},
        'children': {'unraid': {'hosts': {'nas.lan': {}},
                                'vars': {'health_left_to_beszel': _group_var('unraid.yaml')}}}}}))
    (tmp_path / 'play.yaml').write_text(yaml.safe_dump([
        {'hosts': 'localhost', 'gather_facts': False,
         'tasks': [{'ansible.builtin.set_fact': {'_beszel_hosts': ['agent', 'nas']}}]},
        {'hosts': 'all:!localhost', 'gather_facts': False, 'vars': play['vars'], 'tasks': tasks}]))
    run = subprocess.run(
        [str(Path(sys.executable).parent / 'ansible-playbook'), '-i', 'inventory.yaml', 'play.yaml'],
        cwd=tmp_path, capture_output=True, text=True, timeout=120,
        env={**os.environ, 'ANSIBLE_CONFIG': str(ROOT / 'ansible.cfg'), 'ANSIBLE_NOCOLOR': '1'})
    assert run.returncode == 0, run.stdout + run.stderr
    ran = {tuple(line.split('RAN ')[1].strip('" ').split()) for line in run.stdout.splitlines() if 'RAN ' in line}
    assert ran == {('bare.lan', 'disk_space'), ('bare.lan', 'memory'), ('bare.lan', 'cpu_load'),
                   ('nas.lan', 'disk_space')}

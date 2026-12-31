"""tasks/monitoring/beszel_quiet.yaml run for real, with a stub `docker` and a stub files/beszel/beszel_quiet.py that log what
they were asked (2026-12-26: a backup of apps made Beszel page a probe that core runs)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_local = Path(sys.executable).parent / 'ansible-playbook'
PLAYBOOK_BIN = str(_local) if _local.exists() else shutil.which('ansible-playbook')
pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

TASK = 'tasks/monitoring/beszel_quiet.yaml'
HUB = '''import json, os, sys
a = sys.argv[1:]
get = lambda k: a[a.index(k) + 1] if k in a else None
with open(os.environ['LOG'], 'a') as f:
    f.write('%s window=%s probes=%s\\n' % (get('--action'), get('--address'),
            ','.join('%s>%s:%s' % (m['address'], m['target'], m['port']) for m in json.loads(get('--monitors')))))
'''
DOCKER = '''#!/bin/sh
echo docker >> "$LOG"
n=$(cat "$STARTING"); [ "$n" -gt 0 ] && echo $((n - 1)) > "$STARTING" && echo id1
exit 0
'''


def _step(action, **extra):
    return {'name': action, 'ansible.builtin.include_tasks': TASK, 'vars': {'beszel_quiet_action': action, **extra}}


def _run(tmp_path, host, tasks):
    play, bindir, log = tmp_path / 'play', tmp_path / 'bin', tmp_path / 'log'
    (play / 'files' / 'beszel').mkdir(parents=True)
    bindir.mkdir()
    for name in ('tasks', 'filter_plugins'):
        (play / name).symlink_to(ROOT / name)
    (play / 'files' / 'beszel' / 'beszel_quiet.py').write_text(HUB)
    (bindir / 'docker').write_text(DOCKER)
    (bindir / 'docker').chmod(0o755)
    log.write_text('')
    (tmp_path / 'starting').write_text('2')
    beszel = {'beszel': {'agent': 'binary'}}
    (play / 'play.yaml').write_text(yaml.safe_dump([{
        'name': 'test', 'hosts': host, 'gather_facts': False, 'tasks': tasks, 'vars': {
            'ansible_become': False, 'ansible_python_interpreter': sys.executable, 'beszel_quiet_health_delay': 0,
            'beszel_hub_url': 'http://hub', 'beszel_alert_defaults': {}, 'beszel_agent_port': 1,
            'vault_homepage_beszel_username': 'u', 'vault_homepage_beszel_password': 'p',
            'vm_definitions': {'core': {'vm_ip': '10.0.0.40', **beszel}, 'apps': {'vm_ip': '10.0.0.41', **beszel},
                               'amp': {'vm_ip': '10.0.0.70', **beszel}},
            'host_definitions': {},
            'beszel_network_monitors': {'core': [
                {'protocol': 'tcp', 'target': '10.0.0.41', 'port': 2525, 'hosts': ['apps']},
                {'protocol': 'icmp', 'target': '1.1.1.1'}]}}}]))
    (tmp_path / 'inv').write_text(f'{host} ansible_connection=local\n')
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", LOG=str(log), STARTING=str(tmp_path / 'starting'))
    env.pop('ANSIBLE_CONFIG', None)
    res = subprocess.run([PLAYBOOK_BIN, '-i', str(tmp_path / 'inv'), 'play.yaml'], cwd=play, env=env,
                         capture_output=True, text=True, timeout=120, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    return log.read_text().splitlines()


def test_a_backup_pauses_the_probes_and_resumes_them_when_the_containers_are_up(tmp_path):
    log = _run(tmp_path, 'apps.lan', [
        _step('open', beszel_quiet_window=False),
        {'ansible.builtin.assert': {'that': '_beszel_probes_paused'}},
        _step('close', beszel_quiet_window=False),
        {'ansible.builtin.assert': {'that': 'not _beszel_probes_paused'}}])
    probe = 'window=None probes=10.0.0.40>10.0.0.41:2525'
    assert log == [f'open {probe}', 'docker', 'docker', 'docker', f'close {probe}']


def test_a_reboot_also_gets_a_window_and_a_host_nobody_probes_is_simple(tmp_path):
    assert _run(tmp_path, 'amp.lan', [_step('open'), _step('close')]) == [
        'open window=10.0.0.70 probes=', 'close window=10.0.0.70 probes=']


def test_nothing_to_tell_the_hub(tmp_path):
    steps = [_step('open', beszel_quiet_window=False), _step('close', beszel_quiet_window=False)]
    assert _run(tmp_path, 'amp.lan', steps) == []

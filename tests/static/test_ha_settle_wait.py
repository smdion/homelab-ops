"""tasks/update/reboot.yaml "Wait for HA services to settle after the reboot".

After a PVE node's reboot the task must wait until every HA service is started AND the services that lived on this
node before the reboot (_ha_home) are back on it. HOME_SIDS used to be set on the pvesh side of the pipe, so python3
never saw it and the home check passed at once. These tests render the task's own script and run it with a fake
pvesh and a no-op sleep on PATH.
"""
import json
import os
import stat
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
NODE = 'node1'


def _walk(tasks):
    for task in tasks or []:
        yield task
        for key in ('block', 'rescue', 'always'):
            yield from _walk(task.get(key))


SETTLE = next(t for t in _walk(yaml.safe_load((ROOT / 'tasks' / 'update' / 'reboot.yaml').read_text()))
              if t.get('name') == 'Wait for HA services to settle after the reboot')


def _svc(sid, node, state='started', request_state='started'):
    return {'type': 'service', 'sid': sid, 'node': node, 'state': state, 'request_state': request_state}


def _run(tmp_path, status, home):
    script = jinja2.Environment().from_string(SETTLE['ansible.builtin.shell']).render(
        ansible_facts={'hostname': NODE}, _ha_home={'stdout': home})
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    (tmp_path / 'status.json').write_text(json.dumps(status))
    for name, body in {'pvesh': f'cat {tmp_path / "status.json"}', 'sleep': 'exit 0'}.items():
        p = bindir / name
        p.write_text(f'#!/bin/sh\n{body}\n')
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    env = dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}')
    return subprocess.run(['bash', '-c', script], capture_output=True, text=True, env=env, timeout=60)


def test_settled_when_home_services_are_back(tmp_path):
    status = [{'type': 'quorum'}, _svc('vm:401', NODE), _svc('vm:402', 'node2')]
    r = _run(tmp_path, status, 'vm:401')
    assert r.returncode == 0 and 'HA_SETTLED' in r.stdout


def test_waits_while_a_home_service_is_still_elsewhere(tmp_path):
    # Right after maintenance mode ends the service reports "started" on the node it was parked on.
    status = [_svc('vm:401', 'node2'), _svc('vm:402', 'node2')]
    r = _run(tmp_path, status, 'vm:401')
    assert r.returncode == 1
    assert 'TIMEOUT: vm:401@node2' in r.stdout


def test_service_not_started_blocks(tmp_path):
    status = [_svc('vm:401', NODE, state='migrate')]
    r = _run(tmp_path, status, 'vm:401')
    assert r.returncode == 1 and 'vm:401=migrate' in r.stdout


@pytest.mark.parametrize('request_state', ['stopped', 'disabled', 'ignored'])
def test_services_not_requested_started_are_ignored(tmp_path, request_state):
    status = [_svc('vm:401', 'node2', state='stopped', request_state=request_state)]
    r = _run(tmp_path, status, 'vm:401')
    assert r.returncode == 0 and 'HA_SETTLED' in r.stdout


def test_no_recorded_home_services(tmp_path):
    status = [_svc('vm:402', 'node2')]
    r = _run(tmp_path, status, '')
    assert r.returncode == 0 and 'HA_SETTLED' in r.stdout

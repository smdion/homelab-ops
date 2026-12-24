"""Plan PR 13: the docker_run role behind the host_containers interface (tasks/docker/docker_stop.yaml and
docker_start.yaml), run through ansible-playbook on localhost with become off.

A stub `docker` (first on PATH) logs its calls and answers `docker ps` from a file. The unRAID DockerClient PHP calls
go through ansible.builtin.shell, whose executable is pointed (module_defaults) at a stub shell that logs them and runs
everything else in bash. So the tests see the exact commands a host would get:
  - unraid + docker_run hosts stop and start through DockerClient (mode 4a), other docker_run hosts with
    docker stop / docker start (mode 4b), in both cases only the enumerated containers minus the excluded ones;
  - a selective stop (mode 1) never reaches the role; a host outside docker_run never touches docker;
  - the start action reads what the stop action registered (_docker_containers), as the callers rely on.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _tool(name):
    local = Path(sys.executable).parent / name
    return str(local) if local.exists() else shutil.which(name)


PLAYBOOK_BIN = _tool('ansible-playbook')

DOCKER = '''#!/bin/bash
echo "docker $*" >> "$FP_LOG"
if [ "$1" = ps ]; then cat "$FP_PS"; fi
exit 0
'''

# The shell module runs "<executable> -c <command>". A DockerClient call is logged as "php <method> <names>".
SHELL = '''#!/bin/bash
if [[ "$2" == *DockerClient* ]]; then
  method=$(grep -oE '(stop|start)Container' <<<"$2" | head -1)
  names=$(grep -oE "^' .*" <<<"$2" | sed "s/^' //")
  echo "php $method $names" >> "$FP_LOG"
  exit 0
fi
exec /bin/bash "$@"
'''

PLAY = '''---
- name: docker_run stop then start through the host_containers interface
  hosts: all
  gather_facts: false
  module_defaults:
    ansible.builtin.shell:
      executable: "{{ fp_shell }}"
  vars:
    docker_maintenance_flag: "{{ fp_dir }}/maint.flag"
  tasks:
    - name: Stop
      ansible.builtin.include_tasks: "{{ root }}/tasks/docker/docker_stop.yaml"
      vars:
        _docker_exclude_containers: "{{ fp_exclude | default([]) }}"
    - name: Start
      ansible.builtin.include_tasks: "{{ root }}/tasks/docker/docker_start.yaml"
'''

RUNNING = ['plex', 'ansible', 'sonarr', 'Semaphore', 'mariadb', 'radarr']
EXCLUDE = ['ansible', 'semaphore', 'mariadb']   # matched case-insensitively, as vars/configs/docker_run.yaml uses it
KEPT = 'plex sonarr radarr'


def run(tmp_path, groups, extra=None):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name, body in (('docker', DOCKER), ('fpshell', SHELL)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / 'ps').write_text('\n'.join(RUNNING) + '\n')
    (tmp_path / 'play.yaml').write_text(PLAY)
    inv = ['all:', '  children:']
    for g in groups:
        inv += ['    %s:' % g, '      hosts:', '        localhost:']
    inv += ['  vars:', '    ansible_connection: local', '    ansible_become: false',
            '    ansible_python_interpreter: %s' % sys.executable]
    (tmp_path / 'inv.yaml').write_text('\n'.join(inv) + '\n')
    log = tmp_path / 'calls.log'
    log.touch()
    env = dict(os.environ, PATH='%s:%s' % (bin_dir, os.environ.get('PATH', '')), FP_LOG=str(log),
               FP_PS=str(tmp_path / 'ps'), ANSIBLE_ROLES_PATH=str(ROOT / 'roles'),
               ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_RETRY_FILES_ENABLED='false')
    cmd = [PLAYBOOK_BIN, '-i', str(tmp_path / 'inv.yaml'), str(tmp_path / 'play.yaml'),
           '-e', 'root=%s' % ROOT, '-e', 'fp_dir=%s' % tmp_path, '-e', 'fp_shell=%s' % (bin_dir / 'fpshell')]
    for k, v in (extra or {}).items():
        cmd += ['-e', '{"%s": %s}' % (k, str(v).replace("'", '"'))]
    r = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
    return log.read_text().splitlines()


pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')


def test_unraid_host_stops_and_starts_through_dockerclient(tmp_path):
    calls = run(tmp_path, ['docker_run', 'unraid'], {'fp_exclude': EXCLUDE})
    assert calls == ['docker ps --format {{.Names}}', 'php stopContainer ' + KEPT, 'php startContainer ' + KEPT]


def test_plain_docker_run_host_uses_docker_stop_and_start(tmp_path):
    calls = run(tmp_path, ['docker_run'], {'fp_exclude': EXCLUDE})
    assert calls == ['docker ps --format {{.Names}}', 'docker stop ' + KEPT, 'docker start ' + KEPT]


def test_no_exclude_list_stops_everything_running(tmp_path):
    calls = run(tmp_path, ['docker_run'])
    assert calls[1:] == ['docker stop ' + ' '.join(RUNNING), 'docker start ' + ' '.join(RUNNING)]


def test_selective_stop_never_reaches_the_role(tmp_path):
    calls = run(tmp_path, ['docker_run', 'unraid'], {'_docker_selective_containers': ['plex']})
    assert calls == ['docker stop plex', 'docker start plex']


def test_host_outside_docker_run_touches_no_container(tmp_path):
    assert run(tmp_path, ['docker_stacks_free']) == []

"""Small guards (roadmap G2 and G3; G1 is in test_amp_build.py): a run that cannot know the live state stops instead of
guessing.

  - G2: an unknown Debian release stops before any Proxmox repo file is touched;
  - G3: a failed container listing on a docker_run host fails the backup instead of copying live data.
"""

from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import Env, PLAYBOOK_BIN, include

ROOT = Path(__file__).resolve().parents[2]

needs_ansible = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# ── G2: Proxmox repos ───────────────────────────────────────────────────────────────────────────────────────────

@needs_ansible
@pytest.mark.parametrize('release,ok', [('bookworm', True), ('trixie', True), ('forky', False)])
def test_unknown_debian_release_is_refused(env, release, ok):
    tasks = yaml.safe_load((ROOT / 'roles/pve_node/tasks/repos.yaml').read_text())
    assert [next(k for k in t if k.startswith('ansible.')) for t in tasks[:2]] == \
        ['ansible.builtin.set_fact', 'ansible.builtin.assert']         # nothing is touched before the check
    probe = {'name': 'Show', 'ansible.builtin.debug': {
        'msg': '{{ _pve_node_releases[pve_node_debian_release].ceph }}|{{ _pve_node_releases[pve_node_debian_release].previous }}|'}}
    rc, out = env.run(tasks[:2] + [probe], extra={'pve_node_debian_release': release})
    assert (rc == 0) is ok, out
    want = {'bookworm': 'ceph-reef||', 'trixie': 'ceph-tentacle|bookworm|', 'forky': 'No repo file was changed'}
    assert want[release] in out


# ── G3: containers on a docker_run host ─────────────────────────────────────────────────────────────────────────

DOCKER = '''#!/bin/sh
case "$1" in
  ps) [ -z "$PS_FAILS" ] || { echo "Cannot connect to the Docker daemon" >&2; exit 1; }
      cat "$RUNNING" ;;
esac
'''
# unRAID's php client: `-q -r <code> stop|start <container>...`. What it cannot do ($STUCK) it only says, and ends well.
PHP = '''#!/bin/bash
action="$4"
shift 4
echo "$action: $*" >> "$DID"
for name in "$@"; do
  if [ "$name" = "$STUCK" ]; then echo "$name: Error code 500"; continue; fi
  grep -vxF -- "$name" "$RUNNING" > "$RUNNING.new"
  mv "$RUNNING.new" "$RUNNING"
  if [ "$action" = start ]; then echo "$name" >> "$RUNNING"; fi
done
'''


@pytest.fixture
def unraid(env, tmp_path):
    """Run tasks on an unRAID server with these containers running: (exit code, output, what unRAID was told, what runs)."""
    env.inventory.write_text(env.inventory.read_text().replace('[docker_stacks]', '[docker_run]'))
    (env.dir / 'files').symlink_to(ROOT / 'files')
    for name, text in (('docker', DOCKER), ('php', PHP)):
        (env.bin / name).write_text(text)
        (env.bin / name).chmod(0o755)
    running, did = tmp_path / 'running', tmp_path / 'did'

    def run(tasks, names, stuck='', fails=''):
        running.write_text(''.join(n + '\n' for n in names))
        rc, out = env.run(tasks, extra={'docker_maintenance_flag': str(tmp_path / 'flag'), 'docker_start_delay': 0},
                          env={'RUNNING': str(running), 'DID': str(did), 'STUCK': stuck, 'PS_FAILS': fails,
                               'UNRAID_PHP_CMD': str(env.bin / 'php')})
        return rc, out, did.read_text().splitlines() if did.exists() else [], running.read_text().split()
    return run


@needs_ansible
@pytest.mark.parametrize('exclude', [[], ['semaphore', 'mariadb']])
@pytest.mark.parametrize('running,fails,want', [
    (['sonarr', 'Semaphore'], '', {0: 'sonarr Semaphore', 2: 'sonarr'}),
    (['semaphore'], '', {0: 'semaphore', 2: None}),               # only an excluded one runs: nothing to stop, no failure
    ([], '', {0: None, 2: None}),
    (['sonarr'], '1', None),
])
def test_failed_listing_is_not_an_empty_list(unraid, running, fails, want, exclude):
    rc, out, did, _ = unraid([include('tasks/docker/docker_stop.yaml', _docker_exclude_containers=exclude)], running,
                             fails=fails)
    assert (rc == 0) is (want is not None), out
    expected = want and want[len(exclude)]
    assert did == (['stop: ' + expected] if expected else [])


# ── a container that does not stop or start is noticed (unRAID's client says so, but ends as a success) ────────────

STOP = include('tasks/docker/docker_stop.yaml', _docker_exclude_containers=['semaphore'])
SAY = {'ansible.builtin.debug': {'msg': 'LEFT:{{ _docker_not_started }}.'}}


@needs_ansible
def test_unraid_containers_stop_and_start_again(unraid):
    rc, out, did, running = unraid([STOP, include('tasks/docker/docker_start.yaml'), SAY], ['web', 'semaphore', 'db'])
    assert rc == 0 and 'LEFT:.' in out, out
    assert did == ['stop: web db', 'start: web db'] and sorted(running) == ['db', 'semaphore', 'web']


@needs_ansible
def test_a_container_that_does_not_stop_fails_the_stop(unraid):
    rc, out, _, _ = unraid([STOP], ['web', 'web2'], stuck='web')
    assert rc != 0 and 'still running: web: Error code 500' in out and 'web2:' not in out, out


@needs_ansible
@pytest.mark.parametrize('go_on', [True, False])
def test_a_container_that_does_not_start_is_named(unraid, go_on):
    listed = {'ansible.builtin.set_fact': {'_docker_containers': {'stdout_lines': ['web', 'db']}}}
    rc, out, did, running = unraid([listed, include('tasks/docker/docker_start.yaml', _docker_ignore_errors=go_on), SAY],
                                   [], stuck='web')
    assert (rc == 0) is go_on and running == ['db'] and len(did) > 1, out      # tried again, and the others came up
    assert ('LEFT:not running: web: Error code 500.' in out) is go_on, out

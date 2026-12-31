"""Backing up a stack that holds a database server (2026-12-26: authentik and crowdsec crashed when the databases
stack stopped under them). tasks/backup/backup_single_stack.yaml runs for real with a stub `docker`, a stub compose
module and a stub archive step; the log shows the order of everything it did."""
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_local = Path(sys.executable).parent / 'ansible-playbook'
PLAYBOOK_BIN = str(_local) if _local.exists() else shutil.which('ansible-playbook')
pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

DOCKER = '''#!/bin/sh
case "$1" in
  ps) case "$*" in
        *Names*) cat "$RUNNING" ;;
        *homelab.backup.paths*) [ -z "$PATHS" ] || echo id1 ;;
        *homelab*) ;;
        *) echo id1 ;;
      esac ;;
  inspect) case "$*" in
             *homelab.backup.paths*) echo "$PATHS" ;;
             *Health*) n=$(cat "$HEALTH_LEFT"); echo "health" >> "$LOG"
                       if [ "$n" -gt 0 ]; then echo $((n - 1)) > "$HEALTH_LEFT"; echo starting; else echo healthy; fi
                       echo ;;
           esac ;;
  stop|start) echo "$*" >> "$LOG" ;;
esac
'''
COMPOSE = '''#!/usr/bin/python3
import os
from ansible.module_utils.basic import AnsibleModule
m = AnsibleModule(argument_spec={'project_src': {}, 'state': {}})
with open(os.environ['LOG'], 'a') as f:
    f.write('compose %s %s\\n' % (os.path.basename(m.params['project_src']), m.params['state']))
m.exit_json(changed=True)
'''
CONTAINERS = {'postgres': {'stack': 'databases'},
              'authentik': {'stack': 'auth', 'compose': {'labels': {'homelab.restore.app': 'authentik'}}},
              'crowdsec': {'stack': 'auth', 'compose': {'labels': {'homelab.restore.app': 'crowdsec'}}},
              'seerr': {'stack': 'media', 'compose': {'labels': {'homelab.restore.app': 'seerr'}}}}


def _run(tmp_path, stack, running=('postgres', 'authentik', 'crowdsec'), unhealthy_polls=0, tar_fails=False,
         paths=(), real_tar=False):
    play = tmp_path / 'play'
    play.mkdir()
    for name in ('vars', 'filter_plugins'):
        (play / name).symlink_to(ROOT / name)
    shutil.copytree(ROOT / 'tasks', play / 'tasks')
    for rel in ('tasks/docker/docker_stop.yaml', 'tasks/docker/docker_start.yaml'):     # the collection's module
        text = (play / rel).read_text()
        assert 'community.docker.docker_compose_v2' in text
        (play / rel).write_text(text.replace('community.docker.docker_compose_v2', 'stub_compose'))
    (play / 'library').mkdir()
    (play / 'library' / 'stub_compose.py').write_text(COMPOSE)
    bindir, log = tmp_path / 'bin', tmp_path / 'log'
    bindir.mkdir()
    (bindir / 'docker').write_text(DOCKER)
    (bindir / 'tar').write_text('#!/bin/sh\necho archive >> "$LOG"\n'
                                + ('exit 2\n' if tar_fails else 'for a; do case "$p" in -cf) : > "$a";; esac; p=$a; done\n'))
    if real_tar:
        (bindir / 'tar').unlink()
    for tool in bindir.iterdir():
        tool.chmod(0o755)
    log.write_text('')
    (tmp_path / 'running').write_text(''.join(c + '\n' for c in running))
    (tmp_path / 'health').write_text(str(unhealthy_polls))
    (tmp_path / 'stacks' / stack).mkdir(parents=True)
    (tmp_path / 'stacks' / stack / 'docker-compose.yaml').write_text('services: {}\n')
    (tmp_path / 'tmp').mkdir()
    app = {name: {'stack': d['stack'], 'db_config': 'db_primary_postgres', 'db_names': [name]}
           for name, d in CONTAINERS.items() if name != 'postgres'}
    play_vars = {
        'ansible_become': False, 'ansible_python_interpreter': sys.executable, '_gz_detect': '_gz=gzip',
        'backup_subtype': 'Appdata', 'backup_tmp_dir': str(tmp_path / 'tmp'), 'backup_base_dir': str(tmp_path / 'out'),
        'stacks_base_path': str(tmp_path / 'stacks'), 'docker_maintenance_flag': str(tmp_path / 'flag'),
        '_stack_backup_results': [], '_backup_stack': stack, 'backup_db_health_delay': 0,
        'db_servers': {'db_primary_postgres': {'db_container_name': 'postgres'},
                       'db_primary_mariadb': {'db_container_name': 'mariadb'}}, 'app_definitions': app,
        'container_definitions': CONTAINERS, 'host_definitions': {},
        'stack_roles': {'core': ['databases', 'auth', 'media'], 'apps': ['apps']}}
    (play / 'play.yaml').write_text(yaml.safe_dump([{
        'name': 'test', 'hosts': 'docker_stacks', 'gather_facts': True, 'gather_subset': ['!all', 'date_time'],
        'vars': play_vars,      # not -e: extra vars would win over the set_fact the tasks record results with
        'tasks': [{'name': 'Back up', 'ansible.builtin.include_tasks': 'tasks/backup/backup_single_stack.yaml'},
                  {'name': 'Result', 'ansible.builtin.debug': {'msg': 'FAILED={{ _stack_backup_results[0].failed }} '
                                                                          'MISSING={{ _stack_backup_results[0].missing'
                                                                          ' | default([]) | join(",") }}.'}}],
    }]))
    (tmp_path / 'inv').write_text('[docker_stacks]\nlocalhost ansible_connection=local\n')
    env = dict(os.environ, PATH='%s:%s' % (bindir, os.environ['PATH']), LOG=str(log), RUNNING=str(tmp_path / 'running'),
               HEALTH_LEFT=str(tmp_path / 'health'), PATHS=','.join(paths), ANSIBLE_NOCOLOR='1', ANSIBLE_FORCE_COLOR='0')
    env.pop('ANSIBLE_CONFIG', None)
    res = subprocess.run([PLAYBOOK_BIN, '-i', str(tmp_path / 'inv'), 'play.yaml'],
                         cwd=play, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert res.returncode == 0, res.stdout + res.stderr
    (tmp_path / 'result').write_text(res.stdout[res.stdout.index('FAILED='):])
    return log.read_text().splitlines(), 'FAILED=True' in res.stdout


def _archived(tmp_path):
    """The members of the one archive the run stored, without the leading tmp_path."""
    archive, = (tmp_path / 'out').rglob('*.tar.gz')
    with tarfile.open(archive) as tar:
        return sorted(os.path.relpath('/' + n, tmp_path) for n in tar.getnames())


def test_every_stack_archive_holds_its_compose_dir(tmp_path):
    # Until 2026-12-27 it was left out of every archive: the path was the literal text '{{ stacks_base_path }}/<stack>'
    _, failed = _run(tmp_path, 'media', real_tar=True)      # no container of it declares a path
    assert not failed
    assert _archived(tmp_path) == ['stacks/media', 'stacks/media/docker-compose.yaml']


def test_a_declared_path_that_is_missing_fails_the_stack_but_keeps_the_rest(tmp_path):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data' / 'f').write_text('x')
    gone = str(tmp_path / 'gone')
    _, failed = _run(tmp_path, 'media', real_tar=True, paths=[str(tmp_path / 'data'), gone])
    assert failed
    assert 'MISSING=%s.' % gone in (tmp_path / 'result').read_text()
    assert _archived(tmp_path) == ['data', 'data/f', 'stacks/media', 'stacks/media/docker-compose.yaml']


def test_apps_stop_before_their_database_and_start_when_it_is_healthy(tmp_path):
    log, failed = _run(tmp_path, 'databases', unhealthy_polls=2)
    assert not failed
    assert log[:8] == ['stop authentik crowdsec', 'compose databases stopped', 'archive', 'compose databases present',
                       'health', 'health', 'health', 'start authentik crowdsec']     # seerr was not running: left alone


def test_other_stacks_stop_nothing_else(tmp_path):
    log, failed = _run(tmp_path, 'auth')
    assert not failed
    assert log == ['compose auth stopped', 'archive', 'compose auth present', 'compose auth present']


def test_apps_start_again_when_the_backup_fails(tmp_path):
    log, failed = _run(tmp_path, 'databases', tar_fails=True)
    assert failed
    assert log == ['stop authentik crowdsec', 'compose databases stopped', 'archive', 'compose databases present',
                   'health', 'start authentik crowdsec']

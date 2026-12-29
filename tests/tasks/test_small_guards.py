"""Small guards (roadmap G1 to G3): a run that cannot know the live state stops instead of guessing.

  - G1: the AMP build stops when there is nothing to restore or when the machine already holds game servers, and only
    deletes the data its own installer made;
  - G2: an unknown Debian release stops before any Proxmox repo file is touched;
  - G3: a failed container listing on a docker_run host fails the backup instead of copying live data.
"""

from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import Env, PLAYBOOK_BIN, include, playbook_task

ROOT = Path(__file__).resolve().parents[2]
AMP = 'bootstrap_amp.yaml'

needs_ansible = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# ── G1: bootstrap_amp ───────────────────────────────────────────────────────────────────────────────────────────

@needs_ansible
@pytest.mark.parametrize('instances,ok', [(None, True), ([], True), (['ADS01', 'Icarus01'], False)])
def test_amp_build_refuses_a_machine_with_game_servers(env, tmp_path, instances, ok):
    home = tmp_path / 'amp'
    home.mkdir()
    if instances is not None:
        (home / '.ampdata' / 'instances').mkdir(parents=True)
        for name in instances:
            (home / '.ampdata' / 'instances' / name).mkdir()
    rc, out = env.run([include('tasks/restore/refuse_live_amp_data.yaml')], extra={'amp_home': str(home)})
    assert (rc == 0) is ok, out
    if not ok:
        assert 'ADS01, Icarus01' in out and 'restore_hosts.yaml' in out


def test_amp_build_checks_before_it_changes_anything():
    plays = yaml.safe_load((ROOT / AMP).read_text())
    names = [p['name'] for p in plays]
    assert names.index('Discover AMP backup archives') < names.index('Provision AMP VM on Proxmox')
    boot = plays[names.index('Bootstrap AMP Ubuntu VM')]
    assert [t.get('ansible.builtin.include_tasks') for t in boot['pre_tasks'][:2]] == \
        [None, 'tasks/restore/refuse_live_amp_data.yaml']
    assert boot['hosts'] == 'amp'               # amp_home is in group_vars/amp.yaml


@needs_ansible
@pytest.mark.parametrize('fresh', [True, False])
def test_amp_data_is_deleted_only_after_a_fresh_install(env, tmp_path, fresh):
    data = tmp_path / 'amp' / '.ampdata'
    data.mkdir(parents=True)
    task = playbook_task(AMP, 'Remove installer-created .ampdata (will restore from backup)')
    rc, out = env.run([task], extra={'amp_home': str(tmp_path / 'amp'), '_ampinstmgr': {'stat': {'exists': not fresh}}})
    assert rc == 0, out
    assert data.exists() is not fresh


def test_amp_installer_is_pinned():
    cfg = yaml.safe_load((ROOT / 'group_vars/amp.yaml').read_text())
    assert cfg['amp_installer_url'].startswith('https://')
    assert len(cfg['amp_installer_sha256']) == 64
    get = playbook_task(AMP, 'Download the AMP installer')['ansible.builtin.get_url']
    assert get['checksum'] == 'sha256:{{ amp_installer_sha256 }}'
    run = playbook_task(AMP, 'Install AMP game server manager (unattended)')['ansible.builtin.shell']
    assert f'exec /bin/bash {get["dest"]} ' in run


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
    want = {'bookworm': 'ceph-reef||', 'trixie': 'ceph-squid|bookworm|', 'forky': 'No repo file was changed'}
    assert want[release] in out


# ── G3: containers on a docker_run host ─────────────────────────────────────────────────────────────────────────

DOCKER = '''#!/bin/sh
case "$1" in
  ps) [ -z "$PS_FAILS" ] || { echo "Cannot connect to the Docker daemon" >&2; exit 1; }
      printf "$RUNNING" ;;
  stop) shift; echo "stopped: $*" >> "$STOPPED" ;;
esac
'''


@needs_ansible
@pytest.mark.parametrize('exclude', [[], ['semaphore', 'mariadb']])
@pytest.mark.parametrize('running,fails,want', [
    ('sonarr\\nSemaphore\\n', '', {0: 'sonarr Semaphore', 2: 'sonarr'}),
    ('semaphore\\n', '', {0: 'semaphore', 2: None}),               # only an excluded one runs: nothing to stop, no failure
    ('', '', {0: None, 2: None}),
    ('sonarr\\n', '1', None),
])
def test_failed_listing_is_not_an_empty_list(env, tmp_path, running, fails, want, exclude):
    env.inventory.write_text(env.inventory.read_text().replace('[docker_stacks]', '[docker_run]'))
    (env.bin / 'docker').write_text(DOCKER)
    stopped = tmp_path / 'stopped'
    rc, out = env.run([include('tasks/docker/docker_stop.yaml', _docker_exclude_containers=exclude)],
                      extra={'docker_maintenance_flag': str(tmp_path / 'flag')},
                      env={'RUNNING': running, 'PS_FAILS': fails, 'STOPPED': str(stopped)})
    assert (rc == 0) is (want is not None), out
    expected = want and want[len(exclude)]
    assert (stopped.read_text() if stopped.exists() else None) == (expected and 'stopped: %s\n' % expected)

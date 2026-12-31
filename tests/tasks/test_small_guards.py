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
AMP, AMP_INSTALL = 'bootstrap_amp.yaml', 'tasks/host/amp_install.yaml'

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
    task = playbook_task(AMP_INSTALL, 'Remove installer-created .ampdata (will restore from backup)')
    rc, out = env.run([task], extra={'amp_home': str(tmp_path / 'amp'), '_ampinstmgr': {'stat': {'exists': not fresh}}})
    assert rc == 0, out
    assert data.exists() is not fresh


def test_amp_installer_is_pinned():
    cfg = yaml.safe_load((ROOT / 'group_vars/amp.yaml').read_text())
    assert cfg['amp_installer_url'].startswith('https://')
    assert len(cfg['amp_installer_sha256']) == 64
    get = playbook_task(AMP_INSTALL, 'Download the AMP installer')['ansible.builtin.get_url']
    assert get['checksum'] == 'sha256:{{ amp_installer_sha256 }}'
    run = playbook_task(AMP_INSTALL, 'Install AMP game server manager (unattended)')['ansible.builtin.shell']
    assert f'exec /bin/bash {get["dest"]} ' in run


GOOD = {'instance': 'ADS01', 'archive': 'a.tar.gz', 'failed': False}
BAD = {'instance': 'Icarus01', 'archive': 'b.tar.gz', 'failed': True, 'reason': 'the archive is damaged'}


@needs_ansible
@pytest.mark.parametrize('results,start_fails,want', [
    ([GOOD], False, ['successful', '✅ ADS01', '1 of 1 game server(s) restored and started']),
    # The others run, and the one that is missing is never a green alert
    ([GOOD, BAD], False, ['failed', '✅ ADS01', '❌ Icarus01', 'not restored: the archive is damaged',
                          '1 of 2 game server(s) restored and started; not restored: Icarus01']),
    ([GOOD], True, ['failed', '✅ ADS01', 'Start all AMP instances: no room left']),
])
def test_amp_build_sends_one_alert_that_says_what_is_missing(env, results, start_fails, want):
    play = next(p for p in yaml.safe_load((ROOT / AMP).read_text()) if p['name'] == 'Install AMP and restore its game servers')
    start = {'name': 'Start all AMP instances', 'ansible.builtin.fail': {'msg': 'no room left'}, 'when': start_fails}
    stand_ins = {
        'tasks/host/amp_install.yaml': {'name': 'Install', 'ansible.builtin.debug': {'msg': 'x'}},
        'tasks/restore/amp_first_restore.yaml': {'name': 'Restore', 'ansible.builtin.set_fact': {'_amp_restore_results': results}},
        'tasks/host/amp_first_start.yaml': start,
    }
    main = next(t for t in play['tasks'] if 'block' in t)
    main['block'] = [stand_ins.get(t.get('ansible.builtin.include_tasks'), t) for t in main['block']]
    alert = next(t for t in main['always'] if t.get('ansible.builtin.include_tasks') == 'tasks/common/notify.yaml')
    fail = next(t for t in main['always'] if 'ansible.builtin.fail' in t)
    main['always'] = [{'name': 'Alert', 'vars': alert['vars'], 'ansible.builtin.debug': {
        'msg': 'ALERT {{ discord_status }} {{ discord_fields | to_json(ensure_ascii=false) }}'}}, fail]
    facts = dict(play['vars'], _restore_instances=[r['instance'] for r in results], controller_fqdn='c',
                 discord_color_failure=1, discord_color_success=2)
    rc, out = env.run(play['tasks'], play_vars=facts)
    said = next(line for line in out.splitlines() if 'ALERT ' in line)
    assert all(word in said for word in want), said
    assert (rc == 0) is (want[0] == 'successful'), out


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

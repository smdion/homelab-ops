"""A machine with AMP (game servers), built by build_ubuntu.yaml: what is decided and refused before anything is built,
what happens to game servers that are there already, and what the one alert says.

The copy on a test VM is never started: it carries the licence of the real server.
"""

import json
from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import Env, PLAYBOOK_BIN, include, playbook_task

ROOT = Path(__file__).resolve().parents[2]
ROLE, NEW = 'roles/amp/tasks/main.yaml', 'tasks/restore/amp_new_machine.yaml'

needs_ansible = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
MACHINES = {
    'core': {'vm_hostname': 'core.lan', 'roles': ['base', 'docker_stacks']},
    'amp': {'vm_hostname': 'amp.lan', 'roles': ['pve_guest', 'base', 'firewall', 'amp'], 'ufw_rules': [{'port': '8080'}],
            'vm_protection': True, 'vm_disk_gb': 128},
    'sandbox': {'vm_hostname': 'sandbox.lan', 'roles': ['base']},
    'test-vm': {'vm_hostname': 'test-vm0.lan', 'roles': ['base', 'docker_host']},
}


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def load(path):
    return yaml.safe_load((ROOT / path).read_text())


# ── The plan, before anything is built ──────────────────────────────────────────────────────────────────────────

def _backups(base, host='amp', games=('ADS01', 'Valtry01', 'Icarus01'), registry=('ADS01', 'Valtry01', 'New01')):
    """Icarus01 was removed from AMP (its backup is kept); New01 has no backup."""
    for name in games:
        for day in ('2026-12-29', '2026-12-30'):
            path = base / host / 'game' / f'{host}_game_{name}_{day}_010000.tar.gz'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('x')
    if registry:
        path = base / host / 'inventory' / f'{host}_inventory_amp_registry_2026-12-30_010000.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([{'InstanceName': name} for name in registry]))


def _plan(env, base, **extra):
    show = {'name': 'Show', 'ansible.builtin.debug': {
        'msg': 'PLAN test={{ _amp_test }} restore={{ _amp_restore }} roles={{ _amp_slot.roles | default([]) | join("+") }} '
               'protected={{ "vm_protection" in _amp_slot }} key={{ _amp_slot.deploy_ssh_key | default("-") }} '
               'files={{ (_restore_archive_map | default({})).values() | map("basename") | join("+") }} '
               'missing={{ _restore_missing | default([]) | join("+") }}'}}
    facts = {'vm_definitions': MACHINES, 'backup_base_dir': str(base),
             'vm_test_sizes': {'medium': {'vm_disk_gb': 60}}}
    rc, out = env.run([include('tasks/restore/amp_build_plan.yaml'), show], play_vars=facts, extra=extra)
    return rc, ' '.join(out.split())


NEWEST = 'files=amp_game_ADS01_2026-12-30_010000.tar.gz+amp_game_Valtry01_2026-12-30_010000.tar.gz missing=New01'


@needs_ansible
@pytest.mark.parametrize('extra,said', [
    ({'vm_name': 'core'}, 'test=False restore=False roles= '),
    ({'vm_name': 'amp'}, 'test=False restore=False roles= '),
    ({'vm_name': 'amp', 'amp_restore': 'yes'}, NEWEST),
    # A test takes the roles of the machine, never its protection against removal or the SSH key
    ({'vm_name': 'test-vm', 'role': 'amp'}, 'test=True restore=True roles=pve_guest+base+firewall+amp protected=False key=False ' + NEWEST),
    ({'vm_name': 'test-vm', 'role': 'amp', 'amp_restore': 'no'}, 'test=True restore=False roles=pve_guest+base+firewall+amp'),
])
def test_what_goes_on_amp(env, tmp_path, extra, said):
    _backups(tmp_path / 'backups')
    rc, out = _plan(env, tmp_path / 'backups', **extra)
    assert rc == 0 and said in out, out


@needs_ansible
@pytest.mark.parametrize('extra,word', [
    ({'vm_name': 'test-vm', 'role': 'sandbox'}, 'role=sandbox is not a machine with AMP'),
    # its restore is tried by other jobs; a run must not build an empty VM and call that a test
    ({'vm_name': 'test-vm', 'role': 'core'}, 'role=core is not a machine with AMP. To try the restore of a machine with Docker stacks use'),
    ({'vm_name': 'core', 'amp_restore': 'yes'}, 'core has none'),
    ({'vm_name': 'test-vm', 'amp_restore': 'yes'}, 'test-vm has none'),
    ({'vm_name': 'amp', 'restore_host': 'amp'}, 'this run restores none'),
    ({'vm_name': 'amp', 'amp_restore': 'yes', 'restore_host': 'oldamp'}, 'no backup of the list of game servers (instances.json) of oldamp'),
    ({'vm_name': 'amp', 'amp_restore': 'yes', 'restore_host': 'half'}, 'no backup of any game server of half'),
])
def test_a_wrong_choice_about_amp_builds_nothing(env, tmp_path, extra, word):
    _backups(tmp_path / 'backups')
    _backups(tmp_path / 'backups', host='half', registry=('Gone01',))
    rc, out = _plan(env, tmp_path / 'backups', **extra)
    assert rc != 0 and 'Nothing was changed' in out and word in out, out


def test_the_build_plans_and_checks_before_it_changes_anything():
    plays = load('build_ubuntu.yaml')
    pre = [t.get('ansible.builtin.include_tasks') for t in plays[0]['pre_tasks']]
    assert 0 < pre.index('tasks/restore/amp_build_plan.yaml') < pre.index('tasks/pve/resolve_pve_api.yaml')
    boot = next(p for p in plays if p['name'] == 'Bootstrap Ubuntu VM')
    block = next(t for t in boot['tasks'] if 'block' in t)['block']
    assert [t.get('ansible.builtin.include_tasks') for t in block[:2]] == \
        ['tasks/restore/refuse_live_amp_data.yaml', 'tasks/vm/bootstrap_vm.yaml']


# ── A machine that has AMP already ──────────────────────────────────────────────────────────────────────────────

@needs_ansible
@pytest.mark.parametrize('instances,ok', [(None, True), ([], True), (['ADS01', 'Icarus01'], False)])
def test_a_machine_with_game_servers_is_never_filled_again(env, tmp_path, instances, ok):
    home = tmp_path / 'amp'
    home.mkdir()
    if instances is not None:
        (home / '.ampdata' / 'instances').mkdir(parents=True)
        for name in instances:
            (home / '.ampdata' / 'instances' / name).mkdir()
    rc, out = env.run([include('tasks/restore/refuse_live_amp_data.yaml')], extra={'amp_home': str(home)})
    assert (rc == 0) is ok, out
    if ok:
        return
    assert 'ADS01, Icarus01' in out and 'restore_hosts.yaml' in out
    rc, out = env.run([include(NEW)], extra={'amp_home': str(home)})
    assert rc == 0 and 'AMP has 2 game server(s) here already: nothing to do' in out, out


def test_the_role_only_installs_and_never_deletes_data():
    """It also runs on the live AMP server (Apply — Host), where the installer may only run when AMP is missing."""
    look, say, install = load(ROLE)
    assert look['ansible.builtin.stat']['path'] == '/usr/bin/ampinstmgr' and 'ansible.builtin.debug' in say
    assert install['when'] == 'not _amp_installed.stat.exists and not ansible_check_mode'
    removed = [t['ansible.builtin.file']['path'] for t in install['block'] if 'ansible.builtin.file' in t]
    assert removed == ['/root/getamp.sh']


def test_the_installer_is_pinned():
    cfg = load('roles/amp/defaults/main.yaml')
    assert cfg['amp_installer_url'].startswith('https://')
    assert len(cfg['amp_installer_sha256']) == 64
    get = playbook_task(ROLE, 'Download the AMP installer')['ansible.builtin.get_url']
    assert get['checksum'] == 'sha256:{{ amp_installer_sha256 }}'
    run = playbook_task(ROLE, 'Run the AMP installer without questions')['ansible.builtin.shell']
    assert f'exec /bin/bash {get["dest"]} ' in run


# ── Filling a new AMP ───────────────────────────────────────────────────────────────────────────────────────────

GOOD = {'instance': 'ADS01', 'archive': 'a.tar.gz', 'failed': False}
BAD = {'instance': 'Icarus01', 'archive': 'b.tar.gz', 'failed': True, 'reason': 'the archive is damaged'}


@needs_ansible
@pytest.mark.parametrize('test,restore,results,start_fails,ran,want', [
    (False, True, [GOOD], False, ['restore', 'start'], ['successful', '✅ ADS01', '1 of 1 game server(s) restored and started']),
    # The others run, and the one that is missing is never a green alert
    (False, True, [GOOD, BAD], False, ['restore', 'start'],
     ['failed', '✅ ADS01', '❌ Icarus01', 'not restored: the archive is damaged',
      '1 of 2 game server(s) restored and started; not restored: Icarus01']),
    (False, True, [GOOD], True, ['restore'], ['failed', '✅ ADS01', 'start: no room left']),
    (False, False, [], False, ['empty', 'start'], ['successful', 'An empty AMP runs']),
    (True, False, [], False, ['empty', 'start'], ['successful', 'An empty AMP runs']),
    # The copy on a test VM carries the licence of the real server
    (True, True, [GOOD], False, ['restore', 'check'],
     ['successful', '1 of 1 game server(s) restored, listed by AMP and not started (test)']),
    (False, True, [GOOD, 'New01'], False, ['restore', 'start'],
     ['failed', '❌ New01', 'it has no backup', '1 of 2 game server(s) restored and started; not restored: New01']),
])
def test_one_alert_says_what_happened(env, tmp_path, test, restore, results, start_fails, ran, want):
    missing, results = [r for r in results if isinstance(r, str)], [r for r in results if isinstance(r, dict)]

    def step(name, **more):
        return {'name': name, 'ansible.builtin.debug': {'msg': 'RAN ' + name}, **more}
    stand_ins = {
        'tasks/restore/amp_first_restore.yaml': {'name': 'restore', 'ansible.builtin.set_fact': {
            '_amp_restore_results': '{{ _amp_restore_results + _done }}'}},
        'tasks/host/amp_create_empty.yaml': step('empty'),
        'tasks/restore/amp_check_copy.yaml': step('check'),
        'tasks/host/amp_first_start.yaml':
            {'name': 'start', 'ansible.builtin.fail': {'msg': 'no room left'}} if start_fails else step('start'),
    }
    tasks = load(NEW)
    main = next(t for t in tasks if 'block' in t)
    main['block'] = [dict(stand_ins[t['ansible.builtin.include_tasks']], when=t['when'])
                     if t.get('ansible.builtin.include_tasks') in stand_ins else t for t in main['block']]
    alert = next(t for t in main['always'] if t.get('ansible.builtin.include_tasks') == 'tasks/common/notify.yaml')
    fail = next(t for t in main['always'] if 'ansible.builtin.fail' in t)
    main['always'] = [{'name': 'Alert', 'vars': alert['vars'], 'ansible.builtin.debug': {
        'msg': 'ALERT {{ discord_status }} {{ discord_fields | to_json(ensure_ascii=false) }}'}}, fail]
    plan = {'name': 'Plan', 'ansible.builtin.set_fact': {
        '_amp_test': test, '_amp_restore': restore, '_vm': {'vm_name': 'amp'}, '_restore_instances': [r['instance'] for r in results],
        '_restore_missing': missing}}
    rc, out = env.run([plan, *tasks], play_vars={'_done': results, 'amp_home': str(tmp_path / 'none'), 'controller_fqdn': 'c',
                                                 'discord_color_failure': 1, 'discord_color_success': 2})
    said = next(line for line in out.splitlines() if 'ALERT ' in line)
    assert all(word in said for word in want), said
    assert [s for s in ('empty', 'start', 'check') if '"msg": "RAN %s"' % s in out] == [s for s in ran if s != 'restore'], out
    assert (rc == 0) is (want[0] == 'successful'), out


LIST = '''[Info/1] AMP Instance Manager v2.8.0.12
Instance ID        │ d6a59edc
Module             │ ADS
Instance Name      │ ADS01
Friendly Name      │ ADS
Running            │ No
Runs in Container  │ No

Instance ID        │ 95021c15
Instance Name      │ Valtry01
Running            │ %s
'''


@needs_ansible
@pytest.mark.parametrize('restored,runs,word', [
    (['ADS01', 'Valtry01'], 'No', None),
    (['ADS01', 'Valtry01', 'Icarus01'], 'No', 'AMP does not list Icarus01'),
    (['ADS01', 'Valtry01'], 'Yes', 'a game server of the copy runs'),
])
def test_the_copy_is_complete_and_does_not_run(env, restored, runs, word):
    check = playbook_task('tasks/restore/amp_check_copy.yaml', 'Check that every game server is listed and none runs')
    rc, out = env.run([check], extra={'_amp_list': {'stdout': LIST % runs}, '_amp_restored': restored})
    assert (rc == 0) is (word is None) and (word or 'AMP lists ADS01, Valtry01') in out, out


def test_the_restore_leaves_amp_stopped():
    """Its service starts every game server that is set to start with the machine."""
    text = (ROOT / 'tasks/restore/amp_first_restore.yaml').read_text()
    assert 'state: stopped' in text and 'state: started' not in text and 'startall' not in text
    # A kept copy that is started again must stay still too; only the start step of a real machine switches it on
    assert 'enabled: false' in text and 'enabled: true' not in text
    assert (ROOT / 'tasks/host/amp_first_start.yaml').read_text().count('enabled: true') == 2

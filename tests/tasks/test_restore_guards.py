"""Restore, rollback and DR guards (roadmap G11 to G14): a run names what it overwrites and repeats the name in confirm.

Refuse-only checks, so they are proven here and never with a restore run:
  - each playbook's own guard task, with its own vars, accepts the named target and refuses everything else;
  - the guard stands before the first task that changes anything;
  - a config archive is unpacked into its own folder, never over /, whatever the operator passes;
  - restore tests only accept a test-pool slot on the test VLAN;
  - no Semaphore template pre-fills confirm.
"""

import base64
import importlib.util
import json
import re
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml
from test_backup_restore_tasks import (Env, PLAYBOOK_BIN, include, make_tar,
                                       playbook_task)

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('check_semaphore_templates', ROOT / 'scripts' / 'check_semaphore_templates.py')
chk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chk)

needs_ansible = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

GUARD = {
    'restore_hosts.yaml': 'Refuse a restore that does not name and confirm its target',
    'restore_databases.yaml': 'Refuse a restore that does not name and confirm its target',
    'restore_app.yaml': 'Refuse a restore that does not name and confirm its target',
    'rollback_docker.yaml': 'Refuse a rollback that does not name and confirm its target',
    'dr_rebuild.yaml': 'Refuse a rebuild that does not confirm its VM',
}


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def guard(env, playbook, extra, group='docker_stacks', **play_vars):
    env.inventory.write_text(env.inventory.read_text().replace('[docker_stacks]', '[%s]' % group))
    return env.run([playbook_task(playbook, GUARD[playbook])], play_vars=play_vars, extra=extra)


# ── the guard of each playbook ──────────────────────────────────────────────────────────────────────────────────

STACKS = {'backup_subtype': 'Appdata', 'stack_assignments': {'localhost': ['auth', 'infra'], 'other': ['infra']}}
RUN = {'backup_subtype': 'Appdata', 'stack_assignments': {}}
CONFIG = {'backup_subtype': 'Config', 'stack_assignments': {}}
PG = {'hosts_variable': 'db_primary_postgres'}
APP = {'_restore_on': 'apps.example.test'}

# playbook, inventory group, play vars, extra vars, the target it expects (None = nothing named)
CASES = [
    ('restore_hosts.yaml', 'docker_stacks', STACKS, {}, None),
    ('restore_hosts.yaml', 'docker_stacks', STACKS, {'stack': 'auth'}, 'auth'),
    ('restore_hosts.yaml', 'docker_stacks', STACKS, {'stack': 'infra'}, 'infra'),
    ('restore_hosts.yaml', 'docker_stacks', STACKS, {'role': 'core'}, 'core'),
    ('restore_hosts.yaml', 'docker_stacks', STACKS, {'restore_host': 'localhost'}, 'localhost'),
    ('restore_hosts.yaml', 'docker_run', RUN, {'restore_host': 'localhost'}, 'localhost'),
    ('restore_hosts.yaml', 'docker_run', RUN, {'stack': 'auth'}, None),                   # not a selector on this host
    ('restore_hosts.yaml', 'proxmox', CONFIG, {}, None),
    ('restore_hosts.yaml', 'proxmox', CONFIG, {'restore_host': 'localhost'}, 'localhost'),
    ('restore_databases.yaml', 'docker_stacks', PG, {}, None),
    ('restore_databases.yaml', 'docker_stacks', PG, {'restore_db': 'authentik'}, 'authentik'),
    ('restore_databases.yaml', 'docker_stacks', PG, {'restore_db': 'all'}, 'db_primary_postgres'),
    ('restore_app.yaml', 'docker_stacks', APP, {}, None),
    ('restore_app.yaml', 'docker_stacks', APP, {'restore_app': 'seerr'}, 'seerr'),
    ('restore_hosts.yaml', 'amp', CONFIG, {}, None),
    ('restore_hosts.yaml', 'amp', CONFIG, {'stack': 'auth'}, None),
    ('restore_hosts.yaml', 'amp', CONFIG, {'amp_instance_filter': 'Minecraft01'}, 'Minecraft01'),
    ('restore_hosts.yaml', 'amp', CONFIG, {'restore_host': 'localhost'}, 'localhost'),
    ('restore_hosts.yaml', 'proxmox', CONFIG, {'amp_instance_filter': 'Minecraft01'}, None),
    ('rollback_docker.yaml', 'docker_stacks', STACKS, {}, None),
    ('rollback_docker.yaml', 'docker_stacks', STACKS, {'stack': 'auth'}, 'auth'),
    ('rollback_docker.yaml', 'docker_stacks', STACKS, {'role': 'core'}, 'core'),
    ('rollback_docker.yaml', 'docker_stacks', STACKS, {'rollback_service': 'seerr', 'stack': 'auth'}, 'seerr'),
    ('dr_rebuild.yaml', 'docker_stacks', {'role': 'core'}, {'vm_name': 'core'}, 'core'),
    ('dr_rebuild.yaml', 'docker_stacks', {'role': 'core'}, {'vm_name': 'test-vm'}, 'test-vm'),
]


@needs_ansible
@pytest.mark.parametrize('playbook,group,play_vars,extra,target', CASES,
                         ids=['%s-%s-%s' % (c[0].split('.')[0], c[1], '+'.join(c[3]) or 'nothing') for c in CASES])
def test_guard(env, playbook, group, play_vars, extra, target):
    rc, out = guard(env, playbook, dict(extra, confirm='yes'), group, **play_vars)
    assert rc != 0 and 'Nothing was changed' in out, out
    if target is None:
        assert 'does not say what to overwrite' in out, out
        return
    assert 'confirm=%s' % target in out, out           # the message says what to type
    env.inventory.write_text(env.inventory.read_text().replace('[%s]' % group, '[docker_stacks]'))
    rc, out = guard(env, playbook, dict(extra, confirm=target), group, **play_vars)
    assert rc == 0, out


@needs_ansible
@pytest.mark.parametrize('extra,ok', [({}, True), ({'restore_app': ''}, True), ({'restore_app': 'sonarr'}, False)])
def test_one_app_has_its_own_playbook(env, extra, ok):
    """Ignored, restore_app=sonarr next to restore_host=liberty would restore all of liberty."""
    rc, out = env.run([playbook_task('restore_hosts.yaml', 'Refuse an app, which has its own playbook')], extra=extra)
    assert (rc == 0) is ok, out
    assert ok or 'by restore_app.yaml' in out, out


@needs_ansible
@pytest.mark.parametrize('extra,empty', [({}, ''), ({'stack': 'auth'}, ''), ({'stack': 'auth', 'role': ''}, 'role'),
                                         ({'stack': None}, 'stack')])
@pytest.mark.parametrize('playbook,task', [('restore_hosts.yaml', 'Refuse a selector without a value'),
                                           ('build_ubuntu.yaml', 'Refuse a choice without a value')])
def test_a_cleared_form_field_is_refused(env, playbook, task, extra, empty):
    """Semaphore sends a field that was filled in and cleared again as an empty value, which "is defined"."""
    extra = {'vm_name' if playbook == 'build_ubuntu.yaml' and k == 'stack' else k: v for k, v in extra.items()}
    empty = 'vm_name' if playbook == 'build_ubuntu.yaml' and empty == 'stack' else empty
    rc, out = env.run([playbook_task(playbook, task)], extra=extra)
    assert (rc == 0) is not bool(empty), out
    assert not empty or '%s was given without a value' % empty in ' '.join(out.split()), out


@needs_ansible
@pytest.mark.parametrize('extra,size', [
    ({'vm_name': 'test-vm'}, '2/4096/20'), ({'vm_name': 'test-vm', 'vm_size': 'large'}, '4/16384/120'),
    ({'vm_name': 'test-vm', 'vm_size': 'huge'}, None), ({'vm_name': 'core', 'vm_size': 'large'}, None)])
def test_only_a_test_vm_takes_a_size(env, extra, size):
    """The sizes the form offers are those of vm_test_sizes; a real server has its size in hosts.yaml."""
    sizes = yaml.safe_load((ROOT / 'group_vars/all/30_pve_platform.yaml').read_text())['vm_test_sizes']
    jobs = yaml.safe_load((ROOT / 'vars/configs/semaphore_templates.yaml').read_text())['semaphore_templates']
    form = next(j for j in jobs if j['playbook'] == 'build_ubuntu.yaml')['survey']
    assert [v['value'] for f in form if f['name'] == 'vm_size' for v in f['values']] == list(sizes)
    small = {'vm_cores': 2, 'vm_memory_mb': 4096, 'vm_disk_gb': 20}
    rc, out = env.run(
        [playbook_task('build_ubuntu.yaml', 'Refuse a size for anything but a test VM'),
         playbook_task('build_ubuntu.yaml', 'Resolve VM definition'),
         {'ansible.builtin.debug': {'msg': 'SIZE={{ _vm.vm_cores }}/{{ _vm.vm_memory_mb }}/{{ _vm.vm_disk_gb }}.'}}],
        play_vars={'vm_definitions': {'test-vm': small, 'core': small}, 'vm_test_sizes': sizes}, extra=extra)
    assert (rc == 0) is (size is not None), out
    assert 'SIZE=%s.' % size in out if size else 'is only for vm_name=test-vm' in ' '.join(out.split()), out


@needs_ansible
@pytest.mark.parametrize('vm_name,size', [('test-vm', '8192/60'), ('core', '4096/20')])
def test_a_whole_server_is_rehearsed_on_a_bigger_test_vm(env, vm_name, size):
    """A real rebuild keeps the size of the definition."""
    small = {'vm_cores': 2, 'vm_memory_mb': 4096, 'vm_disk_gb': 20}
    sizes = yaml.safe_load((ROOT / 'group_vars/all/30_pve_platform.yaml').read_text())['vm_test_sizes']
    rc, out = env.run(
        [playbook_task('dr_rebuild.yaml', 'Resolve VM and stack configuration'),
         {'ansible.builtin.debug': {'msg': 'SIZE={{ _vm.vm_memory_mb }}/{{ _vm.vm_disk_gb }}.'}}],
        play_vars={'vm_definitions': {'test-vm': small, 'core': small}, 'vm_test_sizes': sizes,
                   'stack_roles': {'core': []}}, extra={'vm_name': vm_name, 'role': 'core'})
    assert rc == 0 and 'SIZE=%s.' % size in out, out


@needs_ansible
@pytest.mark.parametrize('group,config', [('pve:pve_standalone:pbs', 'proxmox'), ('unraid', 'unraid_os'),
                                          ('docker_run', 'docker_run'), ('amp', 'amp')])
def test_the_settings_follow_from_the_choice(env, group, config):
    """The form of "Restore — Files [Host]" asks for the group only."""
    expr = yaml.safe_load((ROOT / 'restore_hosts.yaml').read_text())[0]['vars']['config_file']
    rc, out = env.run([{'name': 'x', 'ansible.builtin.assert': {'that': "config_file == '%s'" % config}}],
                      play_vars={'config_file': expr}, extra={'hosts_variable': group})
    assert rc == 0, out


APP_CHECKS = {
    'app_definitions': {'authentik': {'stack': 'auth'}, 'sonarr': {'containers': ['sonarr']}, 'radarr': {'containers': ['radarr']},
                        'semaphore': {'db_names': ['semaphore']}},
    'stack_assignments': {'localhost': ['auth']}}


@needs_ansible
@pytest.mark.parametrize('app,group,target,reason', [
    ('authentik', 'docker_stacks', 'localhost', ''),
    ('sonarr', 'unraid', 'localhost', ''),
    ('semaphore', 'docker_stacks', 'localhost', 'Valid apps: authentik, sonarr'),    # a database, not an app
    ('authentik', 'unraid', 'liberty', 'must be a host with the stack auth'),
    ('sonarr', 'docker_stacks', 'localhost', 'must be an unRAID host'),
    ('authentik', 'docker_stacks', None, ''),                                         # found in the definitions
    ('sonarr', 'unraid', None, ''),
    ('radarr', 'unraid', None, 'do not name one host for radarr'),
    ('authentik', 'docker_stacks', 'localh', 'does not run on localh'),               # no part of a name
])
def test_restore_app_only_accepts_the_apps_own_host(env, app, group, target, reason):
    env.inventory.write_text(env.inventory.read_text().replace('[docker_stacks]', '[%s]' % group)
                             + '[unraid]\n[docker_stacks]\n[all:vars]\nhost_definition={"unraid_containers": ["sonarr", "plex"]}\n')
    rc, out = env.run([playbook_task('restore_app.yaml', name) for name in (
        'Find the host the app runs on', 'Assert restore_app is an app that can be restored',
        'Assert the target is a host the app can run on')] + [{'ansible.builtin.debug': {'msg': 'ON={{ _restore_on }}.'}}],
        play_vars=APP_CHECKS, extra=dict({'restore_app': app}, **({'restore_target': target} if target else {})))
    assert reason or 'ON=localhost.' in out, out
    assert (rc == 0) is not bool(reason) and reason in out, out


@needs_ansible
@pytest.mark.parametrize('playbook', ['restore_hosts.yaml', 'rollback_docker.yaml'])
def test_a_stack_on_two_hosts_of_the_run_is_refused(env, playbook):
    env.inventory.write_text(env.inventory.read_text() + 'other ansible_connection=local\n')
    task = playbook_task(playbook, GUARD[playbook])
    # ansible_play_hosts_all of a play on both hosts; the play itself stays on localhost
    task['vars'] = {k: v.replace('ansible_play_hosts_all', "['localhost', 'other']") for k, v in task['vars'].items()}
    rc, out = env.run([task], play_vars=STACKS, extra={'stack': 'infra', 'confirm': 'infra'})
    assert rc != 0 and 'is on localhost and other' in out, out
    rc, out = env.run([task], play_vars=STACKS, extra={'stack': 'infra', 'role': 'core', 'confirm': 'infra'})
    assert rc == 0, out


@needs_ansible
@pytest.mark.parametrize('extra,ok', [
    ({'role': 'core', 'vm_name': 'core'}, True),
    ({'role': 'core', 'vm_name': 'test-vm'}, True),
    ({'role': 'core'}, False),                        # used to default to the production VM
    ({'vm_name': 'core'}, False),
    ({'role': 'core', 'vm_name': 'apps'}, False),
])
def test_dr_rebuild_needs_a_matching_role_and_vm(env, extra, ok):
    rc, out = env.run([playbook_task('dr_rebuild.yaml', 'Assert role and vm_name are given and belong together')],
                      extra=extra)
    assert (rc == 0) is ok, out


def _pre_tasks(playbook):
    """The tasks before the first play that has the guard, up to and including the guard."""
    for play in yaml.safe_load((ROOT / playbook).read_text()):
        names = [t.get('name') for t in play.get('pre_tasks') or []]
        if GUARD[playbook] in names:
            return play['pre_tasks'][:names.index(GUARD[playbook]) + 1]
    raise AssertionError('%s: no guard in pre_tasks' % playbook)


@pytest.mark.parametrize('playbook', sorted(GUARD))
def test_nothing_changes_before_the_guard(playbook):
    reads = {'ansible.builtin.assert', 'ansible.builtin.set_fact', 'ansible.builtin.meta', 'ansible.builtin.slurp',
             'ansible.builtin.debug', 'ansible.builtin.include_tasks'}
    includes = {'tasks/common/resolve_scope.yaml', 'tasks/common/pre_task_assertions.yaml',
                'tasks/restore/confirm_target.yaml', 'tasks/common/refuse_empty_vars.yaml'}
    for t in _pre_tasks(playbook):
        assert reads & set(t), '%s: %r runs before the guard' % (playbook, t.get('name'))
        assert t.get('ansible.builtin.include_tasks', 'tasks/restore/confirm_target.yaml') in includes, t.get('name')
    assert _pre_tasks(playbook)[-1]['ansible.builtin.include_tasks'] == 'tasks/restore/confirm_target.yaml'


@pytest.mark.parametrize('playbook', ['restore_app.yaml', 'restore_databases.yaml', 'restore_hosts.yaml',
                                      'rollback_docker.yaml'])
def test_clean_up_and_alert_come_before_the_logging_database(playbook):
    """It may be the very thing being restored: without it only the row is missing (restore design, rule 4)."""
    text = (ROOT / playbook).read_text()
    first_row = text.index('tasks/restore/log_restore.yaml')
    for clean_up in ('state: absent', 'ansible.builtin.raw: ro'):
        assert clean_up not in text[first_row:], clean_up
    assert 'tasks/common/notify.yaml' in text[:first_row]


def test_a_failed_rebuild_frees_its_slot_before_the_logging_database():
    """Its row was refused once, and the test VM ran on."""
    text = (ROOT / 'dr_rebuild.yaml').read_text()
    assert text.index('Free the test slot of a failed restore') < text.index('Log restore to maintenance table')


@pytest.mark.parametrize('names,length', [(1, 47), (7, 255)])
def test_the_record_of_a_whole_server_fits_its_field(names, length):
    """Seven archive names are longer than source_file (sql/init.sql), and the whole row was refused."""
    assert 'source_file VARCHAR(255)' in ' '.join((ROOT / 'sql/init.sql').read_text().split())
    arg = playbook_task('tasks/restore/log_restore.yaml', 'Log restore to MariaDB')
    arg = arg['ansible.mariadb.mariadb_query']['positional_args'][2]
    files = ', '.join(['core_appdata_authentik_2026-12-30_140502.tar.gz'[:47]] * names)
    out = jinja2.Environment(autoescape=False).from_string(arg).render(restore_source_file=files)
    assert len(out) == length and files.startswith(out.removesuffix(' …')), out


# ── G12: a config archive never lands on the running system ─────────────────────────────────────────────────────

@needs_ansible
@pytest.mark.parametrize('extra', [{}, {'restore_extract_root': '/'}])
@pytest.mark.parametrize('subtype', ['Config', 'Appdata'])
def test_monolithic_restore_target(env, tmp_path, subtype, extra):
    archive = make_tar(tmp_path / 'backup.tar.gz', ['etc/hosts', 'mnt/user/appdata/x/y.txt'])
    staging = tmp_path / 'staging'
    staging.mkdir()
    (env.dir / 'filter_plugins').unlink()
    # The real file, with the archive lookup replaced: which archive is picked is tested elsewhere
    tasks = yaml.safe_load((ROOT / 'tasks' / 'restore' / 'restore_monolithic.yaml').read_text())
    block = tasks[0]['block']
    block[0]['ansible.builtin.set_fact'] = {'_archive_file': {'stdout': str(archive)}}
    tasks.append({'name': 'result', 'ansible.builtin.debug': {'msg': 'DETAIL={{ _restore_detail | default("") }}'}})
    tasks.append({'name': 'failed', 'ansible.builtin.fail': {'msg': 'restore failed'},
                  'when': 'restore_failed | default(false)'})
    rc, out = env.run(tasks, gather=True, extra=extra, play_vars={
        'backup_subtype': subtype, 'backup_tmp_dir': str(staging), 'config_file': 'x', 'backup_base_dir': '/none',
        'host_stacks': [], 'stacks_base_path': '/opt/stacks', 'app_definitions': {},
        'docker_maintenance_flag': str(tmp_path / 'flag')})
    assert rc == 0, out
    landed = sorted(str(p.relative_to(env.root)) for p in env.root.rglob('*') if p.is_file())
    folders = list(staging.glob('restored_config_*'))
    if subtype == 'Appdata':
        assert landed == ['etc/hosts', 'mnt/user/appdata/x/y.txt'] and not folders, (landed, out)
        return
    assert len(folders) == 1 and folders[0].stat().st_mode & 0o777 == 0o700, out
    inside = str(folders[0]).lstrip('/')
    assert landed == ['%s/etc/hosts' % inside, '%s/mnt/user/appdata/x/y.txt' % inside], (landed, out)
    assert 'config unpacked to %s' % folders[0] in out, out
    assert 'tasks/docker/' not in out and not env.docker_calls(), out      # Docker was left running


# ── Semaphore runs the restores: none may take it away under itself ─────────────────────────────────────────────

@needs_ansible
@pytest.mark.parametrize('in_semaphore, in_place, containers, ok', [
    (True, True, ['plex', 'semaphore'], False),
    (False, True, ['plex', 'semaphore'], True),       # from a laptop
    (True, True, ['plex'], True),                     # another machine
    (True, False, ['plex', 'semaphore'], True),       # a config archive goes into its own folder
])
def test_a_restore_that_stops_its_own_semaphore_is_refused(env, in_semaphore, in_place, containers, ok):
    rc, out = env.run([playbook_task('tasks/restore/restore_monolithic.yaml', 'Refuse a restore that stops the Semaphore it runs in')],
                      play_vars={'_restore_in_place': in_place, 'host_definition': {'unraid_containers': containers}},
                      extra={'_is_semaphore': in_semaphore})
    assert (rc == 0) is ok and (ok or 'Nothing was changed. Semaphore runs on localhost' in out), out


@needs_ansible
@pytest.mark.parametrize('in_semaphore, extra, ok', [
    (True, {'restore_db': 'semaphore'}, False),
    (True, {'restore_db': 'all'}, False),
    (True, {'restore_db': 'all', 'skip_dbs': 'semaphore'}, True),
    (True, {'restore_db': 'filerun'}, True),
    (False, {'restore_db': 'all'}, True),
])
def test_semaphores_own_database_is_not_restored_from_semaphore(env, in_semaphore, extra, ok):
    rc, out = env.run([playbook_task('restore_databases.yaml', 'Refuse to restore the database of the Semaphore this runs in')],
                      play_vars={'db_names': ['filerun', 'semaphore']}, extra={'_is_semaphore': in_semaphore, **extra})
    assert (rc == 0) is ok and (ok or 'skip_dbs=semaphore' in out), out


@needs_ansible
@pytest.mark.parametrize('before, not_started, failed, says', [
    (False, '', False, ''),
    (False, 'web: exited (1)', True, 'restored, but it does not start: web: exited (1)'),
    (True, 'web: exited (1)', True, 'no archive'),       # keeps its own reason
])
def test_a_restored_stack_that_does_not_start_counts_as_failed(env, before, not_started, failed, says):
    this = {'stack': 'b', 'failed': before, **({'reason': 'no archive'} if before else {})}
    rc, out = env.run([
        {'ansible.builtin.set_fact': {'_stack_restore_results': [{'stack': 'a', 'failed': False}, this],
                                      '_docker_not_started': not_started, '_restore_stack_item': 'b'}},
        playbook_task('tasks/restore/restore_single_stack.yaml',
                      'Record a stack that did not start as failed — {{ _restore_stack_item }}'),
        {'ansible.builtin.assert': {'that': [
            "_stack_restore_results | map(attribute='stack') | list == ['a', 'b']", 'not _stack_restore_results[0].failed',
            '_stack_restore_results[1].failed == %s' % failed,
            "_stack_restore_results[1].reason | default('') == '%s'" % says]}}])
    assert rc == 0, out


# ── G15: temp files are private, one folder per run, gone afterwards; safety dumps stay ─────────────────────────

RESTORE_FILES = sorted(set((ROOT / 'tasks' / 'restore').glob('*.yaml')) | {ROOT / p for p in GUARD}
                       - {ROOT / 'tasks' / 'restore' / 'verify_archives.yaml',       # both read on the controller only
                          ROOT / 'tasks' / 'restore' / 'verify_host_archive.yaml'})


@pytest.mark.parametrize('path', RESTORE_FILES, ids=lambda p: p.name)
def test_nothing_restored_is_readable_by_others(path):
    def walk(node):
        if isinstance(node, list):
            for n in node:
                yield from walk(n)
        elif isinstance(node, dict):
            yield node
            for n in node.values():
                yield from walk(n)
    for t in walk(yaml.safe_load(path.read_text())):
        copy, sync = t.get('ansible.builtin.copy'), t.get('ansible.posix.synchronize')
        if copy and 'src' in copy:
            assert copy['mode'] == '0600', t['name']
        if sync:
            assert '--chmod=F600' in sync['rsync_opts'], t['name']
        if (t.get('ansible.builtin.file') or {}).get('state') == 'directory' and 'temp' in t.get('name', '').lower():
            assert t['ansible.builtin.file']['mode'] == '0700', t['name']


@needs_ansible
def test_the_archive_copy_is_private(env, tmp_path):
    archive = make_tar(tmp_path / 'backup.tar.gz', ['opt/x/y.txt'])
    archive.chmod(0o644)
    staging = tmp_path / 'staging'
    staging.mkdir()
    rc, out = env.run([include('tasks/restore/restore_appdata.yaml', _restore_archive_path=str(archive),
                               backup_tmp_dir=str(staging), _restore_app_name='x')], play_vars={'app_definitions': {}})
    assert rc == 0, out
    assert (staging / 'restore.tar.gz').stat().st_mode & 0o777 == 0o600


@needs_ansible
@pytest.mark.parametrize('playbook', ['restore_hosts.yaml', 'rollback_docker.yaml'])
def test_run_folder_is_made_and_removed(env, tmp_path, playbook):
    base = tmp_path / 'backup'
    look = {'name': 'look', 'ansible.builtin.stat': {'path': '{{ backup_tmp_dir }}'}, 'register': 'seen'}
    show = {'name': 'show', 'ansible.builtin.debug': {
        'msg': 'SEEN={{ {"mode": seen.stat.mode, "mine": seen.stat.pw_name == ansible_facts.user_id,'
               ' "base": _restore_tmp_base, "dir": backup_tmp_dir} | to_json }}'}}
    rc, out = env.run([playbook_task(playbook, "Set the run's own temp folder"),
                       playbook_task(playbook, "Create the run's own temp folder"), look, show,
                       playbook_task(playbook, "Remove the run's own temp folder")],
                      play_vars={'backup_tmp_dir': '%s/' % base, 'with_backup': 'yes'}, gather=True)
    assert rc == 0, out
    assert '\\"mode\\": \\"0700\\"' in out and '\\"mine\\": true' in out, out
    assert '%s/restore_' % base in out and list(base.iterdir()) == [], out


@pytest.mark.parametrize('path,expected', [
    ('restore_databases.yaml', 'backup_tmp_dir'),
    ('restore_app.yaml', '_app_db_server.backup_tmp_dir'),
    ('tasks/restore/rollback_restore_dbs.yaml', '_restore_tmp_base'),
])
def test_safety_dumps_outlive_the_run(path, expected):
    line = next(ln for ln in (ROOT / path).read_text().splitlines() if '_safety_dir:' in ln)
    assert line.split(': ', 1)[1].strip('"') == "{{ '' if skip_pre_backup | default(false) | bool else %s }}" % expected


# ── Retire — VM: the name comes from a drop-down, so removing repeats it ────────────────────────────────────────

@needs_ansible
@pytest.mark.parametrize('extra,ok', [
    ({}, True),                                               # report only
    ({'retire_apply': 'false', 'confirm': ''}, True),         # the form as it opens
    ({'retire_apply': 'true'}, False),
    ({'retire_apply': 'true', 'confirm': 'yes'}, False),
    ({'retire_apply': 'true', 'confirm': 'othervm'}, False),
    ({'retire_apply': 'true', 'confirm': 'myvm'}, True),
])
def test_retire_removes_only_the_vm_whose_name_is_repeated(env, extra, ok):
    plays = yaml.safe_load((ROOT / 'retire_vm.yaml').read_text())
    guards = [t for play in plays for block in play.get('tasks', []) for t in block.get('block', [])
              if t.get('name') == 'Assert the request is valid']
    assert len(guards) == 2, 'one for a VM, one for a container'
    for task in guards:
        rc, out = env.run([task], play_vars={'retire_apply': False, 'vm_definitions': {'myvm': {'vm_id': 900}}},
                          extra=dict(extra, vm_name='myvm'))
        assert (rc == 0) is ok, out
        assert ok or 'confirm=myvm' in out and 'Nothing was changed' in out, out


# ── G14: restore tests run on test slots only ───────────────────────────────────────────────────────────────────

SLOTS = {'vm_test_slot_base': 1300, 'vm_test_slot_count': 10, 'pve_api_port': 8006, 'pve_vip': '192.0.2.1'}


@needs_ansible
@pytest.mark.parametrize('vm,ok', [
    ({'vm_id': '1300', 'vm_vlan_tag': '99'}, True),
    ({'vm_id': 1309, 'vm_vlan_tag': 99}, True),
    ({'vm_id': 1310, 'vm_vlan_tag': 99}, False),      # past the pool
    ({'vm_id': 101}, False),                          # a production VM
    ({'vm_id': 202, 'vm_vlan_tag': 1682}, False),     # tagged, but not a test slot
    ({'vm_id': 1300, 'vm_vlan_tag': ''}, False),      # the vault has no test VLAN: production network
])
def test_only_a_tagged_test_slot_passes(env, vm, ok):
    rc, out = env.run([include('tasks/vm/pre_test_assertions.yaml', _require_test_slot=True)],
                      play_vars=dict(SLOTS, vm_name='x', vm_definitions={'x': vm}, stack_assignments={}))
    assert (rc == 0) is ok, out
    assert ok or 'only runs on a test slot' in out, out


def test_every_restore_test_asks_for_a_test_slot():
    for playbook, name in (('test_backup_restore.yaml', 'Run shared test pre-flight assertions'),
                           ('verify_isolation.yaml', 'Assert VM is a test-pool slot on the test VLAN'),
                           ('build_ubuntu.yaml', 'Refuse a restore test on anything but a test-pool slot')):
        assert playbook_task(playbook, name)['vars']['_require_test_slot'] is True, playbook
    assert playbook_task('dr_rebuild.yaml', 'Run shared test pre-flight assertions')['vars']['_require_test_slot'] \
        == '{{ vm_name != role }}'


@needs_ansible
@pytest.mark.parametrize('vm,ok', [({'vm_id': 1301, 'vm_vlan_tag': ''}, False), ({'vm_id': 101}, True)])
def test_isolation_check_fails_on_an_untagged_slot(env, vm, ok):
    rc, out = env.run([include('tasks/vm/verify_network_isolation.yaml')], play_vars=dict(SLOTS, _vm=vm))
    assert (rc == 0) is ok, out
    assert ok or 'NETWORK ISOLATION BREACH' in out, out


@needs_ansible
@pytest.mark.parametrize('vm_id,host,rc_ok,put', [
    ('1301', '192.0.2.5', True, 'address replace 192.0.2.5/32 dev lo\nallow proto tcp to 192.0.2.5'),
    ('101', '192.0.2.5', False, ''),                  # a production VM never answers for the live databases
    ('1301', 'no-such-host.invalid', False, ''),
])
def test_only_a_test_slot_holds_the_address_of_the_databases(env, tmp_path, vm_id, host, rc_ok, put):
    log = tmp_path / 'ip.log'
    for name in ('ip', 'ufw'):
        (env.bin / name).write_text('#!/bin/sh\ncase "$*" in "address replace"*|allow*) echo "$*" >> %s;; esac\n' % log)
        (env.bin / name).chmod(0o755)
    rc, out = env.run([include('tasks/vm/hold_database_address.yaml')],
                      play_vars=dict(SLOTS, _vm={'vm_id': vm_id}, vault_db_host_primary=host))
    assert (rc == 0) is rc_ok, out
    assert (log.read_text().strip() if log.exists() else '') == put, out


def test_the_apps_are_restored_after_the_address_is_set():
    """Before it, a restored app would look for the live database, which the test network blocks."""
    text = (ROOT / 'test_backup_restore.yaml').read_text()
    order = [text.index('tasks/vm/%s.yaml' % n) for n in ('verify_network_isolation', 'hold_database_address')]
    assert order == sorted(order) and order[1] < text.index('tasks/restore/restore_app_step.yaml')


@needs_ansible
@pytest.mark.parametrize('state, passed, says', [
    ('running healthy', True, ''),
    ('running unhealthy', False, 'crowdsec is running unhealthy'),
    ('running starting', False, 'crowdsec is running starting'),        # one second after the start this was a pass
    ('running no-check', False, 'nothing can tell whether it works'),
], ids=['healthy', 'unhealthy', 'starting', 'no-check'])
def test_a_restored_app_passes_only_when_its_health_says_so(env, state, passed, says):
    block = yaml.safe_load((ROOT / 'tasks/restore/restore_app_step.yaml').read_text())[1]
    names = [t['name'].split(' — ')[0] for t in block['block']]
    last = block['block'][names.index('Look whether the app runs'):]
    assert [t['name'].split(' — ')[0] for t in last][-1] == 'Record successful restore for {{ _test_app }}'
    rc, out = env.run([dict({'vars': {k: block['vars'][k] for k in ('_app_plan', '_unraid_appsdir')}}, block=last),
                       {'debug': {'msg': 'PASSED {{ _app_restore_results | map(attribute="app") | join }}'}}],
                      play_vars={'_test_app': 'crowdsec', '_app_restore_results': [], 'docker_appsdir': '/opt',
                                 'docker_health_poll_timeout': 0, '_app_check_delay': 0,
                                 'app_definitions': {'crowdsec': {'stack': 'proxy'}},
                                 'container_definitions': {'crowdsec': {'compose': {'labels': {
                                     'homelab.restore.app': 'crowdsec'}}}}},
                      env={'APP_STATE': state})
    assert (rc == 0 and 'PASSED crowdsec' in out) is passed, out
    assert says in out


@needs_ansible
@pytest.mark.parametrize('action, state', [('stop', 'stopped'), ('start', 'present')])
@pytest.mark.parametrize('named, runs', [({'_docker_selective_stacks': ['mealie']}, True), ({}, False)])
def test_a_named_stack_is_switched_on_a_host_in_no_group(env, action, state, named, runs):
    """A test VM is in no group. The stop and the start of a restore test were skipped there, so the files of a backup
    went under a running app, which then counted as restored."""
    env.inventory.write_text(env.inventory.read_text().replace('[docker_stacks]', '[test_target]'))
    path = 'tasks/docker/docker_%s.yaml' % action
    task = next(t for t in yaml.safe_load((ROOT / path).read_text()) if t['name'].endswith('the Compose stacks'))
    assert task['community.docker.docker_compose_v2']['state'] == state
    seen = {'name': 'Switch', 'ansible.builtin.debug': {'msg': 'SWITCHED {{ item }}'}, 'loop': task['loop'], 'when': task['when']}
    rc, out = env.run([seen], play_vars=dict(named, host_stacks=['other']))
    assert rc == 0 and ('SWITCHED mealie' in out) is runs and 'SWITCHED other' not in out, out


def test_the_restore_test_stops_and_starts_the_app_around_its_data():
    steps = [t['name'].split(' — ')[0] for t in
             yaml.safe_load((ROOT / 'tasks/restore/restore_app_step.yaml').read_text())[1]['block']]
    order = [steps.index(s) for s in ('Stop the app before the restore', 'Restore the databases on the test VM',
                                      'Restore appdata on test VM', 'Write its config files as they are now',
                                      'Start the app on what came back', 'Look whether the app runs')]
    assert order == sorted(order)


@needs_ansible
def test_the_restore_test_names_the_apps_that_ran_out_of_memory(env):
    """A good restore has no 'oom' field at all; the report stopped every run with "No test named 'default'"."""
    task = playbook_task('test_backup_restore.yaml', 'Report OOM-killed apps (if any)')
    results = [{'app': 'good', 'passed': True}, {'app': 'broken', 'passed': False, 'oom': False}]
    rc, out = env.run([task], play_vars={'_app_restore_results': results})
    assert rc == 0 and 'OOM-killed apps detected' not in out, out
    rc, out = env.run([task], play_vars={'_app_restore_results': [*results, {'app': 'big', 'passed': False, 'oom': True}]})
    assert rc == 0 and 'OOM-killed apps detected: big.' in out, out


@needs_ansible
@pytest.mark.parametrize('before, apps', [
    ([{'assert': {'that': False, 'fail_msg': 'no room'}}], {'one': 'Check: no room', 'two': 'Check: no room'}),
    ([{'set_fact': {'_app_restore_results': [{'app': 'one', 'passed': True}]}},
      {'assert': {'that': False, 'fail_msg': 'no room'}}], {'one': None, 'two': 'Check: no room'}),
    ([{'set_fact': {'_app_restore_results': [{'app': 'one', 'passed': True}, {'app': 'two', 'passed': True}]}}],
     {'one': None, 'two': None}),
], ids=['before-the-first', 'halfway', 'all-done'])
def test_an_app_the_restore_test_never_reached_counts_as_failed(env, before, apps):
    """A test that ended early was reported as successful, or not at all."""
    block = dict(playbook_task('test_backup_restore.yaml', 'Restore the apps'), block=[dict(t, name='Check') for t in before])
    rc, out = env.run([block, playbook_task('test_backup_restore.yaml', 'Collect app restore results from test VM'),
                       {'debug': {'msg': 'RESULT {{ _all_results | to_json | b64encode }} END'}}],
                      play_vars={'_vm': {'vm_hostname': 'localhost'}, '_test_apps': ['one', 'two']})
    assert rc == 0, out
    results = json.loads(base64.b64decode(re.search(r'RESULT (\S+) END', out)[1]))
    assert {r['app']: r['passed'] for r in results} == {app: not why for app, why in apps.items()}
    assert all(r['detail'].endswith('ended before it: ' + apps[r['app']]) for r in results if apps[r['app']])


@pytest.mark.parametrize('accepts, rc, says', [
    ('--skip-password', 0, 'password reset successful on attempt 1'),
    ('MYSQL_PWD=from-the-vault', 0, 'the password was right already'),
    ('nothing', 1, 'both without a password and with the one from the vault'),
])
def test_the_password_reset_accepts_a_database_that_is_right_already(tmp_path, accepts, rc, says):
    """Restoring again on the same machine: the first run set the password, so the login without one is refused."""
    task = playbook_task('tasks/db/reset_db_auth.yaml', 'Wait for MariaDB to stabilize and reset root password')
    for name, body in (('docker', 'case " $* " in *" nc "*|*" %s "*) exit 0;; esac; exit 1' % accepts), ('sleep', 'exit 0')):
        (tmp_path / name).write_text('#!/bin/sh\n%s\n' % body)
        (tmp_path / name).chmod(0o755)
    out = subprocess.run(['sh', '-c', task['ansible.builtin.shell']], input='DB_PASSWORD=from-the-vault\n', text=True,
                         capture_output=True, check=False, timeout=60,
                         env={'PATH': '%s:/usr/bin:/bin' % tmp_path, 'MARIA_CONTAINER': 'mariadb'})
    assert out.returncode == rc and says in out.stdout, out


@pytest.mark.parametrize('port_after, rc, says', [(3, 0, 'successful on attempt 4'), (999, 1, 'no network port')])
def test_no_password_goes_into_the_temporary_server_of_a_first_start(tmp_path, port_after, rc, says):
    """That server takes the login but has no port, and the image can only stop it while the password is empty."""
    task = playbook_task('tasks/db/reset_db_auth.yaml', 'Wait for MariaDB to stabilize and reset root password')
    docker = ('case " $* " in *" nc "*) echo x >> {0}/nc; [ $(wc -l < {0}/nc) -gt {1} ];;\n'
              '*) [ $(wc -l < {0}/nc) -gt {1} ] || echo early >> {0}/early;; esac').format(tmp_path, port_after)
    for name, body in (('docker', docker), ('sleep', 'exit 0')):
        (tmp_path / name).write_text('#!/bin/sh\n%s\n' % body)
        (tmp_path / name).chmod(0o755)
    (tmp_path / 'nc').write_text('')
    out = subprocess.run(['sh', '-c', task['ansible.builtin.shell']], input='DB_PASSWORD=from-the-vault\n', text=True,
                         capture_output=True, check=False, timeout=60,
                         env={'PATH': '%s:/usr/bin:/bin' % tmp_path, 'MARIA_CONTAINER': 'mariadb'})
    assert out.returncode == rc and says in out.stdout, out
    assert not (tmp_path / 'early').exists()


# ── Semaphore templates, dr_rebuild_all.sh ──────────────────────────────────────────────────────────────────────

def test_no_template_prefills_confirm():
    reg = yaml.safe_load((ROOT / 'vars' / 'configs' / 'semaphore_templates.yaml').read_text())
    # The other two ask only when they delete or set back: tests/tasks/test_vm_state_guards.py
    assert chk.CONFIRM_TARGET_PLAYBOOKS == set(GUARD) | {'build_ubuntu.yaml', 'deploy_semaphore_templates.yaml'}
    assert chk.prefilled_confirm(reg) == []
    for bad in ({'playbook': 'restore_app.yaml', 'arguments': '["-e", "confirm=yes"]'},
                {'playbook': 'rollback_docker.yaml', 'environment': 'e'},
                {'playbook': 'dr_rebuild.yaml', 'arguments': '["-e", "role=core", "-e", "confirm=core"]'}):
        assert chk.prefilled_confirm({'semaphore_templates': [dict(bad, name='T')],
                                      'semaphore_environments': [{'name': 'e', 'json': {'confirm': 'yes'}}]}), bad


@pytest.mark.parametrize('args,runs', [
    (['core,apps', 'confirm=core,apps', '-e', 'x=1'], 2),
    (['core,apps', 'confirm=yes'], 0),
    (['core'], 0),
    (['core', 'confirm=core', '-e', 'vm_name=apps'], 0),
])
def test_dr_rebuild_all_confirms_each_role(tmp_path, args, runs):
    log = tmp_path / 'log'
    stub = tmp_path / 'ansible-playbook'
    stub.write_text('#!/bin/bash\necho "$*" >> %s\n' % log)
    stub.chmod(0o755)
    proc = subprocess.run(['bash', str(ROOT / 'scripts' / 'dr_rebuild_all.sh'), *args], capture_output=True, text=True,
                          env={'PATH': '%s:/usr/bin:/bin' % tmp_path}, check=False)
    calls = log.read_text().splitlines() if log.exists() else []
    assert len(calls) == runs and (proc.returncode == 0) is bool(runs), proc.stdout + proc.stderr
    if runs:
        assert '-e role=apps -e vm_name=apps -e confirm=apps' in calls[1]
        assert ['skip_db=yes' in c for c in calls] == [True, False]      # core holds the logging database

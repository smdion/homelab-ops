"""The two verify kinds with a task file of their own: databases (tasks/restore/verify_databases.yaml) and whole-host
archives (tasks/restore/verify_host_archive.yaml). The per-name archives are in test_backup_restore_tasks.py.

Each runs the way tasks/restore/verify_job.yaml calls it: inside a block whose rescue reads the reason of a failure. Both must
leave nothing behind, whether the backup was good or not.
"""

import gzip
import json
import os
import tarfile

import pytest
import yaml
from test_backup_restore_tasks import (  # noqa: F401  (env is the fixture)
    ROOT, _json_msg, debug, env, include, make_tar, playbook_task, pytestmark)

JOB = 'tasks/restore/verify_job.yaml'
DATABASES = 'tasks/restore/verify_databases.yaml'
HOST_ARCHIVE = 'tasks/restore/verify_host_archive.yaml'


def _run(env, path, play_vars, stub=None, extra=None):   # noqa: F811
    """Returns (rows, checked files, reason): reason is what the playbook's rescue would see, '' when it got through."""
    reason = playbook_task(JOB, 'Set verify failed flag')
    tasks = [{'name': 'as the playbook does', 'block': [include(path)], 'rescue': [reason]},
             debug('ROWS={{ combined_results | to_json }}'),
             debug('FILES={{ _verify_archives | default([]) | map(attribute="stdout") | map("basename") | list | to_json }}'),
             debug('REASON={{ {"why": _verify_reason | default("")} | to_json }}')]
    rc, out = env.run(tasks, play_vars=dict({'combined_results': []}, **play_vars), extra=extra,
                      env=dict({'TAR_PASSTHROUGH': '1'}, **(stub or {})))
    assert rc == 0, out
    return _json_msg(out, 'ROWS='), _json_msg(out, 'FILES='), _json_msg(out, 'REASON=')['why']


# ── databases ───────────────────────────────────────────────────────────────────────────────────────────────────

def _dumps(tmp_path, names=('full', 'other')):
    folder = tmp_path / 'share' / 'core' / 'database'
    folder.mkdir(parents=True)
    (tmp_path / 'share' / 'tmp').mkdir()
    (tmp_path / 'host').mkdir()
    for name in names:
        dump = folder / ('core_database_postgres.%s_2026-12-28_001500.sql.gz' % name)
        dump.write_bytes(gzip.compress(b'CREATE TABLE t (id int);\n' * 10 + b'-- dump complete\n'))
    return {'backup_base_dir': str(tmp_path / 'share'), 'backup_tmp_dir': str(tmp_path / 'host'), 'backup_ext': 'sql.gz',
            'db_names': ['full', 'other'], 'db_container_name': 'postgres', 'db_username': 'postgres',
            'db_password': 'pw', 'is_postgres': True, 'is_mariadb': False}


def _statements(env):   # noqa: F811
    return [c['argv'][c['argv'].index('-c') + 1] for c in env.docker_calls() if '-c' in c['argv']]


def test_databases_are_restored_counted_and_dropped(env, tmp_path):   # noqa: F811
    rows, files, reason = _run(env, DATABASES, _dumps(tmp_path), {'TABLE_COUNT': '12', 'EMPTY_DB': '_restore_test_other'})
    assert reason == ''
    assert [(r['db_name'], r['table_count'], r['status'], r['problem']) for r in rows] == [
        ('full', '12', 'success', ''), ('other', '0', 'failed', 'the restored copy has no tables')]
    assert files == [r['source_file'] for r in rows]
    dropped = [s for s in _statements(env) if s.startswith('DROP DATABASE')]
    for name in ('full', 'other'):
        assert any('"_restore_test_%s"' % name in s for s in dropped)
    assert all('_restore_test_' in s for s in dropped), 'only the throw-away databases are ever dropped'
    assert os.listdir(tmp_path / 'host') == []


def test_a_dump_that_does_not_restore_gives_the_reason_and_leaves_nothing(env, tmp_path):   # noqa: F811
    rows, files, reason = _run(env, DATABASES, _dumps(tmp_path), {'RESTORE_FAIL': '1'})
    assert rows == [] and len(files) == 2
    assert '_restore_test_full' in reason and 'failed' in reason, reason
    last = _statements(env)[-2:]
    assert ['_restore_test_full' in last[0], '_restore_test_other' in last[1]] == [True, True], last
    assert all(s.startswith('DROP DATABASE') for s in last), last
    assert os.listdir(tmp_path / 'host') == [], 'the copies of the dumps go too'


def test_a_failed_clean_up_does_not_hide_the_reason(env, tmp_path):   # noqa: F811
    _rows, _files, reason = _run(env, DATABASES, _dumps(tmp_path), {'DOCKER_EXEC_FAIL': 'postgres'})
    assert 'Drop temp database' not in reason and '_restore_test_full' in reason, reason
    assert os.listdir(tmp_path / 'host') == []


def test_a_database_without_a_dump_stops_before_anything_is_restored(env, tmp_path):   # noqa: F811
    rows, _files, reason = _run(env, DATABASES, _dumps(tmp_path, names=['full']))
    assert rows == [] and reason == 'No backup found on controller for: other'
    assert env.docker_calls() == []


# ── whole-host archives ─────────────────────────────────────────────────────────────────────────────────────────

GOOD = {'vms': [{'xml_file': 'vm.xml'}],
        'counts': {'nvram_backup': 1, 'nvram_source': 1, 'tpm_files_backup': 0, 'tpm_files_source': 0}}


def _archive(env, tmp_path, entries, job='proxmox', manifest=None):   # noqa: F811
    share = tmp_path / 'share'
    folder = share / 'localhost' / 'config'
    folder.mkdir(parents=True)
    (share / 'tmp').mkdir()
    archive = folder / ('localhost_config_%s_2026-12-27_020000.tar.gz' % job)
    if manifest is None:
        make_tar(archive, entries)
    else:
        tree = tmp_path / 'tree' / 'unraid-system'
        (tree / 'libvirt').mkdir(parents=True)
        (tree / 'manifest.json').write_text(json.dumps(manifest))
        for name in entries:
            (tree / name).write_text('x')
        with tarfile.open(archive, 'w:gz') as tar:
            tar.add(tree, 'unraid-system')
    return archive, {'backup_base_dir': str(share), 'backup_subtype': 'Config', 'config_file': job, 'backup_name': 'Host'}


def test_a_good_host_archive(env, tmp_path):   # noqa: F811
    archive, play_vars = _archive(env, tmp_path, ['etc/hosts', 'etc/fstab'])
    rows, files, reason = _run(env, HOST_ARCHIVE, play_vars)
    assert (reason, files) == ('', [archive.name])
    assert rows == [{'db_name': 'Host', 'source_file': archive.name, 'table_count': '2', 'problem': '',
                     'status': 'success'}]
    assert os.listdir(tmp_path / 'share' / 'tmp') == []


def test_an_empty_host_archive_fails(env, tmp_path):   # noqa: F811
    _archive_file, play_vars = _archive(env, tmp_path, [])
    rows, _files, _reason = _run(env, HOST_ARCHIVE, play_vars)
    assert [(r['status'], r['problem']) for r in rows] == [('failed', 'the archive is empty')]


def test_a_cut_off_host_archive_stops_with_nothing_left(env, tmp_path):   # noqa: F811
    archive, play_vars = _archive(env, tmp_path, ['etc/f%d' % i for i in range(50)])
    archive.write_bytes(archive.read_bytes()[:-200])
    rows, _files, reason = _run(env, HOST_ARCHIVE, play_vars)
    assert rows == [] and reason
    assert os.listdir(tmp_path / 'share' / 'tmp') == []


def test_no_host_archive(env, tmp_path):   # noqa: F811
    archive, play_vars = _archive(env, tmp_path, ['etc/hosts'])
    archive.unlink()
    rows, _files, reason = _run(env, HOST_ARCHIVE, play_vars)
    assert rows == [] and reason == 'No config backup found for localhost on controller'


@pytest.mark.parametrize('manifest,entries,problem', [
    (GOOD, ['vm.xml', 'libvirt/etc-libvirt-qemu.tar'], ''),
    (dict(GOOD, counts=dict(GOOD['counts'], nvram_backup=0)), ['vm.xml', 'libvirt/etc-libvirt-qemu.tar'], 'counts'),
    (GOOD, ['libvirt/etc-libvirt-qemu.tar'], 'vm.xml'),
    (None, ['boot/config/go'], 'missing unraid-system/manifest.json')])
def test_an_unraid_archive_needs_its_vm_files_and_says_which_is_missing(env, tmp_path, manifest, entries, problem):   # noqa: F811
    _archive_file, play_vars = _archive(env, tmp_path, entries, job='unraid_os', manifest=manifest)
    rows, _files, _reason = _run(env, HOST_ARCHIVE, play_vars)
    assert rows[0]['status'] == ('failed' if problem else 'success'), rows
    assert problem in rows[0]['problem'] and bool(problem) == bool(rows[0]['problem']), rows
    assert os.listdir(tmp_path / 'share' / 'tmp') == []


def test_the_kind_is_the_jobs_subtype():
    """unRAID has two whole-host archives (Appdata and Config): the pick must not mix them up."""
    first = yaml.safe_load((ROOT / HOST_ARCHIVE).read_text())[0]
    assert 'backup_latest(backup_subtype, config_file, host=inventory_hostname' in str(first)


# ── every database server in one run ─────────────────────────────────────────────────────────────────────────────

def test_a_bad_server_does_not_stop_the_next_one_and_the_run_names_it(env, tmp_path):   # noqa: F811
    """verify_backups.yaml with hosts_variable=databases, its own plays: two servers on this host, one somewhere else. The
    first has a database without a dump; the second is still verified, with its own name, password and dumps."""
    settings = _dumps(tmp_path)
    share, staging = settings['backup_base_dir'], settings['backup_tmp_dir']
    server = {'db_host': 'localhost', 'db_username': 'u', 'db_password': 'pw', 'is_mariadb': False, 'is_postgres': True,
              'backup_tmp_dir': staging, 'db_names': ['full', 'other'], 'db_container_deps': {}}
    servers = {'bad': dict(server, db_container_name='broken', db_names=['gone']),
               'good': dict(server, db_container_name='postgres'),
               'elsewhere': dict(server, db_container_name='far', db_host='other.example.test')}
    main = yaml.safe_load((ROOT / 'verify_backups.yaml').read_text())[1]
    quiet = env.dir / 'quiet.yaml'          # alerts and log rows, as lines to read
    quiet.write_text(yaml.safe_dump([{'name': 'Say it', 'ansible.builtin.debug': {
        'msg': 'ALERT={{ discord_name }}/{{ discord_status }}.' }, 'when': 'discord_name is defined'}]))
    job = (ROOT / JOB).read_text()
    for shared in ('common/notify', 'restore/log_restore', 'common/clear_attention', 'common/assert_disk_space'):
        job = job.replace('tasks/%s.yaml' % shared, str(quiet))
    (env.dir / 'job.yaml').write_text(job)
    tasks = [dict(t, **({'ansible.builtin.include_tasks': str(env.dir / 'job.yaml')}
                        if 'ansible.builtin.include_tasks' in t else {})) for t in main['tasks']]

    def verify(steps, **extra):
        return env.run(steps, play_vars={'config_file': '{{ hosts_variable }}', '_servers_here': main['vars']['_servers_here'],
                                         'db_servers': servers, 'host_stacks': []},
                       vars_files=['vars/configs/jobs/{{ config_file }}.yaml'], env={'TABLE_COUNT': '3'},
                       extra=dict({'hosts_variable': 'databases', 'backup_base_dir': share}, **extra))
    rc, out = verify(tasks)
    assert rc != 0 and 'Backup verification failed: Database (broken): No backup found on controller for: gone' in out, out
    alerts = [line.split('ALERT=')[1].split('.')[0] for line in out.splitlines() if 'ALERT=' in line]
    assert alerts == ['Database (broken)/failed', 'Database (postgres)/successful'], out
    rc, out = verify([debug('HERE={{ _servers_here | to_json }}')], only_server='good')
    assert rc == 0 and _json_msg(out, 'HERE=') == ['good'], out


# ── who gets which kind ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('groups,play_vars,ran', [
    (['docker_stacks'], {'src_raw_files': ['/opt']}, ['per-stack']),
    (['amp'], {}, ['AMP instance']),
    (['proxmox'], {'src_raw_files': ['/etc']}, ['whole host']),
    (['db_primary_postgres'], {'is_postgres': True, 'src_raw_files': ['/opt']}, ['databases']),
    (['docker_stacks'], {'is_mariadb': True, 'src_raw_files': ['/opt']}, ['databases'])])
def test_each_host_gets_its_kind(env, groups, play_vars, ran):   # noqa: F811
    python = env.inventory.read_text().split('ansible_python_interpreter=')[1].strip()
    env.inventory.write_text(''.join('[%s]\nlocalhost ansible_connection=local ansible_python_interpreter=%s\n'
                                     % (g, python) for g in groups))
    db = playbook_task(JOB, 'Verify database dumps')
    config = playbook_task(JOB, 'Verify config archives')
    state = playbook_task(JOB, 'Initialize verify state')
    kinds = {'verify_databases.yaml': 'databases', 'verify_host_archive.yaml': 'whole host'}

    def shown(t):                             # the include, replaced by a line that says which kind would run
        target = os.path.basename(t['ansible.builtin.include_tasks'])
        t = dict(t, **{'ansible.builtin.debug': {'msg': 'KIND=%s.' % kinds.get(target, '{{ _verify_label }}')}})
        del t['ansible.builtin.include_tasks']
        return t
    config['block'] = [shown(t) for t in config['block'] if 'ansible.builtin.include_tasks' in t]
    rc, out = env.run([state, shown(db), config],
                      play_vars=dict({'host_stacks': ['a'], 'stacks_base_path': '/opt/stacks', 'backup_name': 'Any',
                                      'db_container_name': 'server'}, **play_vars))
    assert rc == 0, out
    assert [line.split('KIND=')[1].split('.')[0] for line in out.splitlines() if 'KIND=' in line] == ran, out

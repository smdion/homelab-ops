"""Backup / restore / verify / rollback logic, run with ansible-playbook against localhost.

Each test runs the real task file (or the real task, read out of its playbook) in a throw-away play. Nothing touches a
real host, database or the vault:
  - `docker` is a stub (tests/tasks/backup_stubs/docker.py, copied into a bin/ dir put first on PATH). It plays pg_dump,
    mysqldump, psql, pg_isready, mysqladmin, `docker cp` and the in-container `sh -c` of the grants dump, logs every
    call, and keeps "container" files under a scratch dir.
  - `tar` is a wrapper that redirects the extract root (-C <dir>) of an extraction into a scratch "filesystem root",
    so the tests see where an archive would have landed without writing outside tmp_path.
  - `become` is switched off with -e ansible_become=false (connection variables override the task keyword).
"""

import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import definitions      # noqa: E402
from backup_names import backup_parse, backup_path      # noqa: E402

STUBS = Path(__file__).resolve().parent / 'backup_stubs'
# One password key per DB server (vars/definitions/db_servers.yaml db_password), never one shared key.
DB_PASSWORDS = {'vault_docker_mariadb_password': 'pw', 'vault_docker_postgres_password': 'pw',
                'vault_db_secondary_postgres_password': 'pw'}
GZ_DETECT = yaml.safe_load((ROOT / 'group_vars' / 'all' / '00_main.yaml').read_text())['_gz_detect']


def _tool(name):
    local = Path(sys.executable).parent / name
    return str(local) if local.exists() else shutil.which(name)


PLAYBOOK_BIN = _tool('ansible-playbook')
pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN or not shutil.which('rsync'),
                                reason='ansible-playbook or rsync not installed')


class Env:
    """A scratch working dir: the repo's tasks/vars/filter_plugins linked in, stubs on PATH, a fake root."""

    def __init__(self, tmp_path):
        self.dir = tmp_path / 'play'
        self.dir.mkdir()
        for name in ('tasks', 'vars', 'filter_plugins'):
            (self.dir / name).symlink_to(ROOT / name)
        self.bin = tmp_path / 'bin'
        self.bin.mkdir()
        for stub, name in (('docker.py', 'docker'), ('mysql.py', 'mysql'), ('tar.sh', 'tar')):
            target = self.bin / name
            text = (STUBS / stub).read_text()
            if stub.endswith('.py'):
                text = '#!%s\n%s' % (sys.executable, text)
            target.write_text(text)
            target.chmod(0o755)
        self.root = tmp_path / 'fsroot'          # where `tar -x -C /...` lands
        self.root.mkdir()
        self.ctr = tmp_path / 'container'        # the stub container's filesystem
        self.ctr.mkdir()
        self.docker_log = tmp_path / 'docker.log'
        self.tar_log = tmp_path / 'tar.log'
        self.inventory = tmp_path / 'inventory.ini'
        self.inventory.write_text(
            '[docker_stacks]\nlocalhost ansible_connection=local ansible_python_interpreter=%s\n' % sys.executable)
        self.env = dict(os.environ,
                        PATH='%s:%s' % (self.bin, os.environ.get('PATH', '')),
                        REAL_TAR=shutil.which('tar'), FAKE_ROOT=str(self.root), FAKE_CTR=str(self.ctr),
                        DOCKER_LOG=str(self.docker_log), TAR_LOG=str(self.tar_log),
                        ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
                        ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false', ANSIBLE_FORCE_COLOR='0',
                        ANSIBLE_FILTER_PLUGINS=str(ROOT / 'filter_plugins'))
        self.env.pop('ANSIBLE_CONFIG', None)

    def run(self, tasks, play_vars=None, extra=None, env=None, gather=False, vars_files=None, hosts='localhost',
            check=False, real_apps=False):
        """real_apps: give the play the repo's app_definitions, which the inventory plugin gives every real play."""
        if real_apps:
            apps = {'app_definitions': definitions.load()['app_definitions']}
            (self.dir / 'app_definitions.yaml').write_text(yaml.safe_dump(apps))
            vars_files = ['app_definitions.yaml', *(vars_files or [])]
        play = {'name': 'test', 'hosts': hosts, 'serial': 1, 'gather_facts': gather,
                'vars': dict({'_gz_detect': GZ_DETECT, '_no_log': False, 'rsync_timeout': 30}, **(play_vars or {})),
                'tasks': tasks}
        if gather:
            play['gather_subset'] = ['!all', 'date_time']
        if vars_files:
            play['vars_files'] = vars_files
        path = self.dir / 'play.yaml'
        path.write_text(yaml.safe_dump([play], sort_keys=False))
        extra_vars = dict({'ansible_become': False}, **(extra or {}))
        proc = subprocess.run([PLAYBOOK_BIN, '-i', str(self.inventory), str(path), '-e', json.dumps(extra_vars),
                               *(['--check'] if check else [])],
                              cwd=self.dir, env=dict(self.env, **(env or {})), capture_output=True, text=True,
                              timeout=300, check=False)
        return proc.returncode, proc.stdout + proc.stderr

    def docker_calls(self):
        if not self.docker_log.exists():
            return []
        return [json.loads(line) for line in self.docker_log.read_text().splitlines()]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def make_tar(path, entries):
    """A gzip tar whose members are exactly `entries` (relative paths of small files), as tar -C <root> would write."""
    with tarfile.open(path, 'w:gz') as tar:
        for name in entries:
            data = ('content of %s\n' % name).encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))
    return path


def playbook_task(playbook, name):
    """The task called `name` in a playbook or task file (searched through blocks), as a dict ready for a test play."""
    def walk(tasks):
        for t in tasks or []:
            if t.get('name') == name:
                yield t
            for key in ('block', 'rescue', 'always'):
                yield from walk(t.get(key))
    content = yaml.safe_load((ROOT / playbook).read_text())
    for play in content if 'hosts' in content[0] else [{'tasks': content}]:
        for section in ('pre_tasks', 'tasks', 'post_tasks'):
            found = list(walk(play.get(section)))
            if found:
                return dict(found[0])
    raise AssertionError('task %r not found in %s' % (name, playbook))


def _json_msg(out, prefix):
    """The JSON after `prefix` in a debug task's msg (the default callback prints `"msg": "<prefix>{...}"`)."""
    for line in out.splitlines():
        if '"msg": "%s' % prefix in line:
            return json.loads(json.loads(line.split('"msg": ', 1)[1])[len(prefix):])
    raise AssertionError('no %s message in output:\n%s' % (prefix, out))


def include(path, **task_vars):
    task = {'name': 'include %s' % path, 'ansible.builtin.include_tasks': path}
    if task_vars:
        task['vars'] = task_vars
    return task


def debug(msg):
    return {'ansible.builtin.debug': {'msg': msg}}


# ---------------------------------------------------------------------------------------------------------------------
# Finding 1: the extract root of tasks/restore/restore_appdata.yaml
# ---------------------------------------------------------------------------------------------------------------------

LAYOUTS = {
    # name: (archive entries, explicit root passed by the caller or None, expected landing dir or None = must fail)
    'monolithic docker_run': (['mnt/user/appdata/sonarr/config.xml'], '/', 'mnt/user/appdata/sonarr/config.xml'),
    'monolithic unraid_os': (['boot/config/ident.cfg'], '/', 'boot/config/ident.cfg'),
    'monolithic proxmox': (['etc/pve/storage.cfg'], '/', 'etc/pve/storage.cfg'),
    'monolithic pikvm': (['etc/kvmd/override.yaml', 'opt/cmd/run.sh'], '/', 'etc/kvmd/override.yaml'),
    'monolithic unifi_network': (['data/unifi/backup.unf'], '/', 'data/unifi/backup.unf'),
    'per-stack, detected (opt)': (['opt/crowdsec/config.yaml'], None, 'opt/crowdsec/config.yaml'),
    'per-stack, detected (mnt label path)': (['mnt/appdata/auth/x.db', 'opt/crowdsec/c.yaml'], None,
                                             'mnt/appdata/auth/x.db'),
    'monolithic, detected (no root passed)': (['mnt/user/appdata/sonarr/config.xml'], None,
                                              'mnt/user/appdata/sonarr/config.xml'),
    'legacy per-stack (-C /opt, appdata dir)': (['authentik_worker/media/a.png'], None,
                                                'opt/authentik_worker/media/a.png'),
    'legacy per-stack (-C /opt, stacks dir)': (['stacks/auth/docker-compose.yaml'], None,
                                               'opt/stacks/auth/docker-compose.yaml'),
    'unknown layout': (['something/else.txt'], None, None),
}


@pytest.mark.parametrize('case', sorted(LAYOUTS))
def test_restore_appdata_extract_root(env, tmp_path, case):
    entries, root, expected = LAYOUTS[case]
    archive = make_tar(tmp_path / 'backup.tar.gz', entries)
    staging = tmp_path / 'staging'
    staging.mkdir()
    task_vars = {'_restore_archive_path': str(archive), 'backup_tmp_dir': str(staging),
                 '_restore_app_name': 'auth'}
    if root:
        task_vars['_restore_extract_root'] = root
    rc, out = env.run([include('tasks/restore/restore_appdata.yaml', **task_vars)], real_apps=True)
    landed = sorted(str(p.relative_to(env.root)) for p in env.root.rglob('*') if p.is_file())
    if expected is None:
        assert rc != 0, out
        assert 'Unrecognised archive layout' in out, out
        assert landed == []
        return
    assert rc == 0, out
    assert expected in landed, (landed, out)
    assert not any(p.startswith('opt/mnt') or p.startswith('opt/boot') or p.startswith('opt/etc')
                   or p.startswith('opt/data') or p.startswith('opt/opt') for p in landed), landed


@pytest.mark.parametrize('asked', [False, True])
def test_restore_keeps_the_live_compose_dir_unless_asked(env, tmp_path, asked):
    """The archive holds docker-compose.yaml and .env, but the deploy renders both: an old .env can hold old passwords."""
    archive = make_tar(tmp_path / 'backup.tar.gz', ['opt/crowdsec/x.yaml', 'opt/crowdsec/opt/stacks/keep.txt',
                                                    'opt/stacks/auth/.env'])
    live = env.root / 'opt' / 'stacks' / 'auth' / '.env'
    live.parent.mkdir(parents=True)
    live.write_text('live')
    staging = tmp_path / 'staging'
    staging.mkdir()
    rc, out = env.run([include('tasks/restore/restore_appdata.yaml', _restore_archive_path=str(archive),
                               backup_tmp_dir=str(staging), _restore_app_name='auth')],
                      real_apps=True,
                      extra={'restore_compose_dir': 'yes'} if asked else None)
    assert rc == 0, out
    assert (env.root / 'opt' / 'crowdsec' / 'x.yaml').exists()
    assert (env.root / 'opt' / 'crowdsec' / 'opt' / 'stacks' / 'keep.txt').exists(), 'only the top-level one is left out'
    assert (live.read_text() == 'live') is not asked


def test_restore_appdata_override_root(env, tmp_path):
    archive = make_tar(tmp_path / 'backup.tar.gz', ['something/else.txt'])
    staging = tmp_path / 'staging'
    staging.mkdir()
    rc, out = env.run([include('tasks/restore/restore_appdata.yaml', _restore_archive_path=str(archive),
                               backup_tmp_dir=str(staging))],
                      extra={'restore_extract_root': '/srv'})
    assert rc == 0, out
    assert (env.root / 'srv' / 'something' / 'else.txt').exists()


# ---------------------------------------------------------------------------------------------------------------------
# Finding 2: tasks/db/db_dump.yaml and db_dump_grants.yaml fail on a failed dump; verify fails on zero tables
# ---------------------------------------------------------------------------------------------------------------------

def _dump(env, tmp_path, mode, engine='postgres', previous=None):
    dest = tmp_path / 'out' / 'backup_app_2026-12-09.sql.gz'
    dest.parent.mkdir(exist_ok=True)
    if previous is not None:
        dest.write_bytes(previous)
    rc, out = env.run([include('tasks/db/db_dump.yaml', _db_name='app', _db_container='postgres',
                               _db_username='postgres', _db_password='pw', _db_dest_file=str(dest),
                               _db_is_postgres=engine == 'postgres', _db_is_mariadb=engine == 'mariadb')],
                      env={'DUMP_MODE': mode})
    return rc, out, dest


@pytest.mark.parametrize('engine', ['postgres', 'mariadb'])
def test_db_dump_good(env, tmp_path, engine):
    rc, out, dest = _dump(env, tmp_path, 'ok', engine)
    assert rc == 0, out
    with gzip.open(dest) as f:
        assert b'dump complete' in f.read()
    assert not Path(str(dest) + '.partial').exists()


@pytest.mark.parametrize('mode', ['fail', 'partial', 'empty', 'tiny'])
@pytest.mark.parametrize('engine', ['postgres', 'mariadb'])
def test_db_dump_failure_fails_task_and_keeps_previous_file(env, tmp_path, mode, engine):
    previous = gzip.compress(b'-- previous good dump\n' * 20)
    rc, out, dest = _dump(env, tmp_path, mode, engine, previous=previous)
    assert rc != 0, out
    assert "Dump database 'app' failed" in out, out
    assert dest.read_bytes() == previous                     # the last good dump is untouched
    assert not Path(str(dest) + '.partial').exists()


def _grants(env, tmp_path, extra_env=None):
    dest = tmp_path / 'grants.sql.gz'
    rc, out = env.run([include('tasks/db/db_dump_grants.yaml', _db_container='mariadb', _db_username='root',
                               _db_password='pw', _db_dest_file=str(dest))],
                      env=dict({'DUMP_MODE': 'ok'}, **(extra_env or {})))
    return rc, out, dest


def test_db_dump_grants_good(env, tmp_path):
    rc, out, dest = _grants(env, tmp_path)
    assert rc == 0, out
    text = gzip.open(dest).read().decode()
    assert "GRANT ALL PRIVILEGES ON `semaphore`.* TO `semaphore`@`%`;" in text, text
    assert "GRANT USAGE ON *.* TO `ledgr`@`%`;" in text, text


@pytest.mark.parametrize('failure', [{'MYSQL_LIST_FAIL': '1'}, {'MYSQL_GRANT_FAIL': 'ledgr'},
                                     {'DOCKER_EXEC_FAIL': 'mariadb'}])
def test_db_dump_grants_failure_fails_task(env, tmp_path, failure):
    rc, out, dest = _grants(env, tmp_path, failure)
    assert rc != 0, out
    assert not dest.exists()
    assert not Path(str(dest) + '.partial').exists()


# ---------------------------------------------------------------------------------------------------------------------
# Finding 3: tasks/db/db_restore.yaml stops on the first SQL error and cleans up its plaintext temp copies
# ---------------------------------------------------------------------------------------------------------------------

def _restore(env, tmp_path, extra_env=None, engine='postgres'):
    src = tmp_path / 'restore_app.sql.gz'
    src.write_bytes(gzip.compress(b'CREATE TABLE t (id int);\n' * 10 + b'-- dump complete\n'))
    rc, out = env.run([include('tasks/db/db_restore.yaml', _db_name='app', _db_container='postgres',
                               _db_username='postgres', _db_password='pw', _db_source_file=str(src),
                               _db_is_postgres=engine == 'postgres', _db_is_mariadb=engine == 'mariadb')],
                      env=extra_env)
    return rc, out


def _restore_copies(env):
    return [c for c in env.docker_calls() if c['argv'][0] == 'cp']


@pytest.mark.parametrize('engine', ['postgres', 'mariadb'])
def test_db_restore_good_cleans_up(env, tmp_path, engine):
    rc, out = _restore(env, tmp_path, engine=engine)
    assert rc == 0, out
    copies = _restore_copies(env)
    assert len(copies) == 1
    assert copies[0]['src_mode'] == '600'                  # written under umask 077
    assert not Path(copies[0]['argv'][1]).exists()          # host temp copy removed
    assert list(env.ctr.rglob('*.sql')) == []               # container temp copy removed
    if engine == 'postgres':
        psql = [c for c in env.docker_calls() if '-f' in c['argv']]
        assert psql and 'ON_ERROR_STOP=1' in psql[0]['argv'] and '--single-transaction' in psql[0]['argv']


def test_db_restore_empties_mariadb_before_the_import(env, tmp_path):
    """PostgreSQL: test_db_restore_real_postgres.py."""
    rc, out = _restore(env, tmp_path, {'MYSQL_IMPORT_COPY': str(tmp_path / 'imported')}, engine='mariadb')
    assert rc == 0, out
    lines = (tmp_path / 'imported').read_text().splitlines()
    assert 'foreign_key_checks=0' in lines[0]
    assert lines[1:3] == ['DROP TABLE IF EXISTS `left_over`;', 'CREATE TABLE t (id int);']


@pytest.mark.parametrize('engine', ['postgres', 'mariadb'])
def test_db_restore_sql_error_fails_and_cleans_up(env, tmp_path, engine):
    rc, out = _restore(env, tmp_path, {'RESTORE_FAIL': '1'}, engine=engine)
    assert rc != 0, out
    assert "Restore database 'app' failed" in out, out
    assert 'relation \\"missing\\" does not exist' in out, out   # the SQL error is shown, not swallowed by tail
    copies = _restore_copies(env)
    assert not Path(copies[0]['argv'][1]).exists()
    assert list(env.ctr.rglob('*.sql')) == []


# ---------------------------------------------------------------------------------------------------------------------
# Finding 4: the pre-restore safety dump is kept and named per restore
# ---------------------------------------------------------------------------------------------------------------------

def test_safety_dump_names_differ_within_a_day(env, tmp_path):
    dest = tmp_path / 'safety'
    dest.mkdir()
    task = include('tasks/restore/pre_restore_safety_dump.yaml', _safety_db_list=['app'],
                   _safety_container='postgres', _safety_username='postgres', _safety_password='pw',
                   _safety_dest_dir=str(dest), _safety_ext='sql.gz', _safety_is_postgres=True,
                   _safety_is_mariadb=False)
    pause = {'ansible.builtin.pause': {'seconds': 1}}
    rc, out = env.run([task, pause, task], env={'DUMP_MODE': 'ok', 'DATABASES_THERE': 'app'})
    assert rc == 0, out
    files = sorted(p.name for p in dest.iterdir())
    assert len(files) == 2, files
    assert all(f.startswith('pre_restore_app_') and f.endswith('.sql.gz') for f in files), files


# ---------------------------------------------------------------------------------------------------------------------
# Findings 5 and 6: combined DB backup (tasks/backup/backup_combined_db_group.yaml)
# ---------------------------------------------------------------------------------------------------------------------

APPS = {
    'semaphore': {'stack': 'infra', 'db_config': 'db_primary_mariadb', 'db_names': ['semaphore']},
    'authentik': {'stack': 'auth', 'db_config': 'db_primary_postgres', 'db_names': ['authentik']},
    'mealie': {'stack': 'apps', 'db_config': 'db_primary_postgres', 'db_names': ['mealie']},
    'immich': {'stack': 'media', 'db_config': 'db_secondary_postgres', 'db_names': ['immich']},
}
DB_SERVERS = ['vars/definitions/db_servers.yaml']


def _db_servers(tmp_path):
    """db_servers.yaml with staging folders this test may write to."""
    text = (ROOT / 'vars/definitions/db_servers.yaml').read_text()
    for folder in ('/backup', '/mnt/user/Backup/ansibletemp/'):
        assert 'backup_tmp_dir: "%s"' % folder in text
        text = text.replace('backup_tmp_dir: "%s"' % folder, 'backup_tmp_dir: "%s"' % (tmp_path / 'staging'))
    copy = tmp_path / 'db_servers.yaml'
    copy.write_text(text)
    return [str(copy)]


def _combined(env, tmp_path, extra_env=None):
    base = tmp_path / 'backup'
    base.mkdir()
    tasks = [
        {'ansible.builtin.set_fact': {'_db_combined_results': [], '_combined_db_failed': False}},
        {'name': 'groups', 'ansible.builtin.include_tasks': 'tasks/backup/backup_combined_db_group.yaml',
         'loop': '{{ db_servers | list }}', 'loop_control': {'loop_var': '_db_server_name'}},
        debug('RESULT={{ {"rows": _db_combined_results, "failed": _combined_db_failed} | to_json }}'),
        debug('LEAK={{ {"is_mariadb": is_mariadb | default("unset"), '
              '"backup_name": backup_name | default("unset")} | to_json }}'),
    ]
    rc, out = env.run(tasks, gather=True, play_vars={'backup_base_dir': str(base)},
                      extra={'app_definitions': APPS, 'vault_db_host_primary': 'localhost',
                             'vault_db_host_secondary': 'localhost', **DB_PASSWORDS,
                             'vault_domain_ext': 'placeholder', '_db_ready_retries': 1, '_db_ready_delay': 0},
                      env=dict({'DUMP_MODE': 'ok'}, **(extra_env or {})), vars_files=_db_servers(tmp_path))
    if rc != 0:
        return rc, out, None, None, base
    return rc, out, _json_msg(out, 'RESULT='), _json_msg(out, 'LEAK='), base


def test_combined_grants_only_from_mariadb(env, tmp_path):
    rc, out, result, leak, base = _combined(env, tmp_path)
    assert rc == 0, out
    grants_calls = [c for c in env.docker_calls() if c['argv'][0] == 'exec' and 'sh' in c['argv']
                    and any('SHOW GRANTS' in a for a in c['argv'])]
    assert [c['container'] for c in grants_calls] == ['mariadb'], grants_calls
    grants = list((base / 'localhost' / 'dbroles').glob('localhost_dbroles_mariadb_*.sql.gz'))
    assert len(grants) == 1
    assert b'GRANT' in gzip.open(grants[0]).read()              # not overwritten with an empty file
    # every file the run left is one the restore side can find, for its owner only
    stored = [p for p in base.rglob('*') if p.is_file()]
    assert sorted(backup_parse(p)['name'] for p in stored) == [
        'mariadb', 'mariadb.semaphore', 'postgres', 'postgres-immich', 'postgres-immich.immich',
        'postgres.authentik', 'postgres.mealie'], stored
    assert all(str(p) == backup_path(base, p.name) and p.stat().st_mode & 0o777 == 0o600 for p in stored), stored
    assert leak == {'is_mariadb': 'unset', 'backup_name': 'unset'}, leak   # nothing leaks into play scope
    assert result['failed'] is False
    assert sorted(r['db_name'] for r in result['rows']) == ['authentik', 'immich', 'mealie', 'semaphore']
    assert all(r['backup_subtype'] == 'Database' for r in result['rows'])


def test_combined_group_failure_is_recorded_and_others_run(env, tmp_path):
    rc, out, result, leak, base = _combined(env, tmp_path, {'READY_FAIL': 'postgres'})
    assert rc == 0, out                     # the group rescues itself; backup_hosts.yaml fails the play at the end
    assert result['failed'] is True
    rows = {r['db_name']: r['backup_rc'] for r in result['rows']}
    assert rows == {'semaphore': 0, 'authentik': 1, 'mealie': 1, 'immich': 0}, rows
    # the group after the failed one still ran
    assert list((base / 'localhost' / 'database').glob('localhost_database_postgres-immich.immich_*.sql.gz'))


def test_combined_single_dump_failure_sets_flag(env, tmp_path):
    rc, out, result, leak, base = _combined(env, tmp_path, {'DUMP_FAIL_DB': 'mealie'})
    assert rc == 0, out
    assert result['failed'] is True
    assert {r['db_name']: r['backup_rc'] for r in result['rows']}['mealie'] == 1


QUERY_STUB = '''
from ansible.module_utils.basic import AnsibleModule
AnsibleModule(argument_spec={k: {'type': 'raw'} for k in (
    'login_host', 'login_port', 'login_user', 'login_password', 'login_db', 'query', 'positional_args')}
    ).exit_json(changed=False, query_result=[[]])
'''


def _database_play(env, tmp_path, extra_env=None, secondary='localhost', prepare=None, nightly=False, extra=None):
    """The first and the last play of a backup_hosts run with with_databases=yes, without the hosts in between; or, with
    nightly, the steps of backup_databases.yaml."""
    base = tmp_path / 'backup'
    base.mkdir()
    for module in ('ansible/mariadb/plugins/modules/mariadb_query.py',
                   'community/general/plugins/modules/discord.py'):     # never called: there is no webhook here
        path = tmp_path / 'collections/ansible_collections' / module
        path.parent.mkdir(parents=True)
        path.write_text(QUERY_STUB)
    with env.inventory.open('a') as f:       # a machine that does not answer: nothing listens on port 1
        f.write('gone ansible_connection=ssh ansible_host=127.0.0.1 ansible_port=1\n')
    result = debug('RESULT={{ {"rows": _db_combined_results, "failed": _combined_db_failed} | to_json }}')
    if nightly:
        play, = yaml.safe_load((ROOT / 'backup_databases.yaml').read_text())
        play_vars = play['vars']
        *before, last = play['tasks']
        tasks = [play['pre_tasks'][0], *before, debug('the hosts come next'), result, last]
    else:
        play_vars = {'config_file': 'docker_stacks', 'with_databases': 'yes'}
        tasks = [*([prepare] if prepare else []), playbook_task('backup_hosts.yaml', 'Dump every database'),
                 debug('the hosts come next'), result, playbook_task('backup_hosts.yaml', 'Say what went wrong')]
    rc, out = env.run(tasks, gather=True, play_vars={**play_vars, 'backup_base_dir': str(base), 'skip_db': True},
                      extra={'app_definitions': APPS, 'vault_db_host_primary': 'localhost',
                             'vault_db_host_secondary': secondary, **DB_PASSWORDS,
                             'vault_domain_ext': 'placeholder', '_db_ready_retries': 1, '_db_ready_delay': 0,
                             'last_failure': 'the reason', 'discord_color_success': 1, 'discord_color_failure': 2,
                             'discord_color_warning': 3, **(extra or {})},
                      env=dict({'DUMP_MODE': 'ok', 'ANSIBLE_COLLECTIONS_PATH': str(tmp_path / 'collections')},
                               **(extra_env or {})), vars_files=_db_servers(tmp_path))
    if 'is not a database server' in out:
        return rc, out, None, base
    assert 'the hosts come next' in out, out      # whatever happens to the dumps, the hosts still get their backup
    return rc, out, _json_msg(out, 'RESULT='), base


def _manifests(base):
    return [json.loads(p.read_text()) for p in base.glob('*/manifest/*.json')]


def test_database_play_dumps_and_lists_every_database(env, tmp_path):
    rc, out, result, base = _database_play(env, tmp_path)
    assert rc == 0 and result['failed'] is False, out
    manifest, = _manifests(base)
    assert (manifest['host'], manifest['job'], manifest['complete']) == ('localhost', 'docker_stacks', True)
    assert manifest['run'] == manifest['stamp']
    assert [f['name'] for f in manifest['files'] if f['kind'] == 'database'] == [
        'mariadb.semaphore', 'postgres-immich.immich', 'postgres.authentik', 'postgres.mealie']


def test_database_play_goes_on_without_an_unreachable_server_and_names_what_is_missing(env, tmp_path):
    rc, out, result, base = _database_play(env, tmp_path, {'DUMP_FAIL_DB': 'mealie'}, secondary='gone')
    assert {r['db_name']: r['backup_rc'] for r in result['rows']} == {
        'semaphore': 0, 'authentik': 0, 'mealie': 1, 'immich': 1}, out
    assert rc != 0 and 'No dump of: ' in out, out
    named = next(line for line in out.splitlines() if 'No dump of: ' in line)
    assert 'mealie' in named and 'immich' in named and 'semaphore' not in named, named
    manifest, = _manifests(base)
    assert manifest['complete'] is False and len([f for f in manifest['files'] if f['kind'] == 'database']) == 2


def test_database_play_keeps_a_later_failure_for_the_end(env, tmp_path):
    blocked = {'ansible.builtin.copy': {'content': 'a file where the folder should be',
                                        'dest': '{{ backup_base_dir }}/localhost/manifest', 'mode': '0600'}}
    folder = {'ansible.builtin.file': {'path': '{{ backup_base_dir }}/localhost', 'state': 'directory', 'mode': '0755'}}
    rc, out, result, _base = _database_play(env, tmp_path, prepare={'block': [folder, blocked]})
    assert result['failed'] is False
    assert rc != 0 and 'The dumps are stored, but a step after them failed: write the list' in out, out


def test_databases_come_before_every_host_and_are_judged_after():
    plays = yaml.safe_load((ROOT / 'backup_hosts.yaml').read_text())
    first, backup, check, judge = [p['hosts'] for p in plays]
    assert first == 'localhost' and backup.startswith('{{ hosts_variable }}') and check == judge == backup
    assert 'combined_db' in yaml.safe_dump(plays[0]) and 'combined_db.yaml' not in yaml.safe_dump(plays[1])
    assert 'ansible.builtin.fail' in plays[3]['tasks'][0]
    # the check starts when the last host is done and its containers run again, on the same settings as the backup
    assert plays[1]['serial'] == 1 and plays[2]['vars']['config_file'] == plays[1]['vars']['config_file']


@pytest.mark.parametrize('spoilt', ['', 'archive', 'dump'])
def test_a_backup_run_checks_what_it_stored(tmp_path, spoilt):
    """The real plays after the databases, with stand-ins for the backup and for the look into the archives: a bad archive
    and an app without its dump each fail the run and are named. h2 stored nothing, so there is nothing to look into."""
    stamp, base = '2027-01-03_020000', tmp_path / 'share'
    for host, kind, name, ext in (('h1', 'appdata', 'web', 'tar.gz'), ('db', 'database', 'mariadb.site', 'sql.gz'),
                                  ('db', 'dbroles', 'mariadb', 'sql.gz')):
        path = Path(backup_path(str(base), '%s_%s_%s_%s.%s' % (host, kind, name, stamp, ext)))
        path.parent.mkdir(parents=True)
        path.write_text('x')
    files = [dict(backup_parse(p.name), file=p.name, size=1) for p in base.rglob('*.gz')]
    if spoilt == 'dump':
        next(base.rglob('*_database_*.sql.gz')).unlink()
    (base / 'h1/manifest').mkdir()
    (base / 'h1/manifest' / ('h1_manifest_docker_stacks_%s.json' % stamp)).write_text(json.dumps(
        {'format': 1, 'run': stamp, 'failed': [], 'files': [{k: f[k] for k in ('file', 'host', 'kind', 'name', 'size')}
                                                           for f in files]}))
    for path, tasks in {
            'backup/host.yaml': [{'ansible.builtin.set_fact': {'_target_stacks': ['web'], '_manifest': {'files': files}},
                                  'when': "inventory_hostname == 'h1'"}],
            'restore/verify_job.yaml': [{'ansible.builtin.debug': {
                'msg': 'LOOKED INTO {{ inventory_hostname }}={{ _verify_only | join(",") }}.'}},
                                        {'ansible.builtin.set_fact': {'_verify_problems': ['Docker: web']},
                                         'when': spoilt == 'archive'}]}.items():
        (tmp_path / 'tasks' / path).parent.mkdir(parents=True)
        (tmp_path / 'tasks' / path).write_text(yaml.safe_dump(tasks))
    host = {'ansible_connection': 'local', 'ansible_python_interpreter': sys.executable}
    (tmp_path / 'inventory.yaml').write_text(yaml.safe_dump({
        'web': {'hosts': {'h1': host, 'h2': host}}, 'control': {'hosts': {'localhost': dict(host, _backup_run=stamp)}}}))
    (tmp_path / 'play.yaml').write_text(yaml.safe_dump(yaml.safe_load((ROOT / 'backup_hosts.yaml').read_text())[1:],
                                                       sort_keys=False))
    extra = {'hosts_variable': 'web', 'with_databases': 'yes', 'backup_base_dir': str(base), 'backup_kind': 'docker_stacks',
             'app_definitions': {'site': {'stack': 'web', 'db_config': 'my', 'db_names': ['site']}},
             'db_servers': {'my': {'db_container_name': 'mariadb', 'is_postgres': False}}}
    done = subprocess.run([PLAYBOOK_BIN, '-i', 'inventory.yaml', 'play.yaml', '-e', json.dumps(extra)], cwd=tmp_path, text=True,
                          env={**{k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')},
                               'ANSIBLE_FILTER_PLUGINS': str(ROOT / 'filter_plugins')}, capture_output=True, check=False)
    out = done.stdout + done.stderr
    assert 'LOOKED INTO h1=web.' in out and 'LOOKED INTO h2' not in out, out
    assert (done.returncode == 0) is (spoilt == ''), out
    assert ('The new backup is not usable: h1: Docker: web' in out) is (spoilt == 'archive'), out
    assert ('This run cannot restore: site (db_database_mariadb.site_%s.sql.gz is gone from the share)' % stamp in out) \
        is (spoilt == 'dump'), out


def test_a_failed_host_does_not_cost_the_later_ones_their_backup(env, tmp_path):
    """The real plays, with a stand-in for the work: h1 fails, `gone` does not answer, h3 is still backed up. Until
    2026-12-30 the run ended at the first of them (serial: 1)."""
    plays = yaml.safe_load((ROOT / 'backup_hosts.yaml').read_text())[1:]
    work = tmp_path / 'tasks/backup'
    work.mkdir(parents=True)
    (work / 'host.yaml').write_text(yaml.safe_dump([
        {'ansible.builtin.fail': {'msg': 'backup failed, see notification'}, 'when': "inventory_hostname == 'h1'"},
        {'ansible.builtin.debug': {'msg': 'DONE {{ inventory_hostname }}'}}]))
    (tmp_path / 'inventory.yaml').write_text(yaml.safe_dump({'all': {
        'vars': {'ansible_python_interpreter': sys.executable, 'backup_kind': 'host', 'serial_ssh_retries': 0},
        'hosts': {'h1': {'ansible_connection': 'local'}, 'gone': {'ansible_host': '127.0.0.1', 'ansible_port': 1},
                  'h3': {'ansible_connection': 'local'}}}}))
    (tmp_path / 'play.yaml').write_text(yaml.safe_dump(plays, sort_keys=False))
    clean = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}

    def run(*args):
        done = subprocess.run([shutil.which('ansible-playbook'), '-i', 'inventory.yaml', 'play.yaml',
                               '-e', 'hosts_variable=all', *args], cwd=tmp_path, env=clean, text=True, capture_output=True)
        return done.returncode, done.stdout + done.stderr
    rc, out = run()
    assert 'DONE h3' in out and 'DONE h1' not in out, out
    assert rc != 0 and 'Backup failed on 2 host(s): gone: unreachable: ' in out, out
    assert '| h1: backup failed, see notification' in out, out
    rc, out = run('--limit', 'h3')
    assert rc == 0 and 'DONE h3' in out, out


def test_the_pikvm_disk_is_writable_only_inside_the_part_that_is_undone():
    tasks = yaml.safe_load((ROOT / 'tasks/backup/host.yaml').read_text())
    writable = [t for t in tasks if 'raw: rw' in yaml.safe_dump(t)]
    assert len(writable) == 1 and 'always' in writable[0]


def test_backup_hosts_cleans_up_before_it_needs_the_logging_database():
    """Roadmap G5: with the database down, a log step ended the play and left the archive (and a writable PiKVM)."""
    tasks = yaml.safe_load((ROOT / 'tasks/backup/host.yaml').read_text())
    names = [t['name'] for t in next(t for t in tasks if 'always' in t)['always']]
    assert names.index('Clean up this host') < names.index('Wait for MariaDB logging database after Docker restart')
    assert names.index('Make sure the containers run again') < names.index('Clean up this host')
    assert 'raw: ro' in yaml.safe_dump(playbook_task('tasks/backup/host.yaml', 'Clean up this host'))
    assert names[-1] == 'Fail this host if the cleanup failed'


@pytest.mark.parametrize('ok', [True, False])
def test_backup_hosts_cleanup_failure_is_kept_for_the_end(env, tmp_path, ok):
    folder = tmp_path / 'locked' / 'run_x'
    folder.mkdir(parents=True)
    if not ok:
        folder.parent.chmod(0o500)
    try:
        rc, out = env.run([playbook_task('tasks/backup/host.yaml', 'Clean up this host'), debug('reported'),
                           playbook_task('tasks/backup/host.yaml', 'Fail this host if the cleanup failed')],
                          extra={'backup_tmp_dir': str(folder), 'backup_kind': 'host'})
    finally:
        folder.parent.chmod(0o700)
    assert 'reported' in out and (rc == 0) is ok, out
    assert folder.exists() is not ok
    if not ok:
        assert 'failed: Remove run-scoped temp directory' in out


def test_database_alert_knows_a_failed_dump():
    notify = yaml.safe_load((ROOT / 'tasks/backup/report_combined_db.yaml').read_text())[0]
    assert '_combined_db_failed' in notify['vars']['discord_status']


def test_nightly_backup_goes_on_when_a_server_fails_and_fails_at_the_end(env, tmp_path):
    rc, out, result, base = _database_play(env, tmp_path, {'READY_FAIL': 'mariadb'}, nightly=True)
    assert {r['db_name']: r['backup_rc'] for r in result['rows']} == {
        'semaphore': 1, 'authentik': 0, 'mealie': 0, 'immich': 0}, out
    assert rc != 0 and 'No dump of: semaphore' in out, out
    manifest, = _manifests(base)
    assert (manifest['job'], manifest['complete'], len(manifest['files'])) == ('databases', False, 5)
    assert not list((tmp_path / 'staging').glob('run_*'))


@pytest.mark.parametrize('server,want', [('db_secondary_postgres', ['immich']),
                                         ('', ['authentik', 'immich', 'mealie', 'semaphore']), ('postgres', None)])
def test_nightly_backup_of_one_server(env, tmp_path, server, want):
    rc, out, result, _base = _database_play(env, tmp_path, nightly=True, extra={'only_server': server})
    if want is None:
        assert rc != 0 and result is None and not env.docker_calls(), out
    else:
        assert rc == 0 and sorted(r['db_name'] for r in result['rows']) == want, out


# ---------------------------------------------------------------------------------------------------------------------
# The manifest (tasks/backup/write_manifest.yaml): what one run stored, with the task as tasks/backup/host.yaml calls it
# ---------------------------------------------------------------------------------------------------------------------

def _manifest_run(env, tmp_path, prepare=None):
    """Two hosts, one after the other, each with one stack; a dump of the first host's second is on the share too."""
    base = tmp_path / 'backup'
    base.mkdir()
    env.inventory.write_text(''.join('%s ansible_connection=local ansible_python_interpreter=%s\n' % (h, sys.executable)
                                     for h in ('core', 'apps')))
    archive = "{{ inventory_hostname | backup_name('appdata', 'auth', ansible_facts.date_time.epoch) }}"
    dump = "{{ 'core' | backup_name('database', 'postgres.app', ansible_facts.date_time.epoch) }}"
    tasks = [
        {'ansible.builtin.set_fact': {
            '_stack_backup_results': [{'stack': 'auth', 'file': archive, 'paths': ['/opt/auth'], 'missing': [],
                                       'failed': False}],
            '_amp_backup_results': [], 'backup_failed': False}},
        include('tasks/backup/store_text.yaml', _store_text='x', _store_file=archive),
        dict(include('tasks/backup/store_text.yaml', _store_text='y', _store_file=dump),
             when="inventory_hostname == 'core'"),
        *([prepare] if prepare else []),
        playbook_task('tasks/backup/host.yaml', 'Write down what this run stored'),
        debug('reported'),
        playbook_task('tasks/backup/host.yaml', 'Fail this host if the cleanup failed'),
        {'ansible.builtin.pause': {'seconds': 1}},                      # the next host starts at another second
    ]
    rc, out = env.run(tasks, gather=True, hosts='core,apps', play_vars={
        'backup_base_dir': str(base), 'config_file': 'docker_stacks', '_is_one_archive': False})
    return rc, out, base


def test_manifest_ties_the_hosts_of_one_run_together(env, tmp_path):
    rc, out, base = _manifest_run(env, tmp_path)
    assert rc == 0, out
    found = {p.parent.parent.name: json.loads(p.read_text()) for p in base.glob('*/manifest/*.json')}
    assert set(found) == {'core', 'apps'}
    core, apps = found['core'], found['apps']
    assert [(f['kind'], f['name']) for f in core['files']] == [('appdata', 'auth'), ('database', 'postgres.app')]
    assert core['files'][0]['paths'] == ['/opt/auth'] and core['complete'] is True
    assert [f['host'] for f in apps['files']] == ['apps']               # not the files of the host before it
    assert core['run'] == apps['run'] == core['stamp'] != apps['stamp']


def test_manifest_failure_is_reported_at_the_end(env, tmp_path):
    blocked = {'ansible.builtin.copy': {'content': 'a file where the folder should be',
                                        'dest': '{{ backup_base_dir }}/core/manifest'}}
    rc, out, _ = _manifest_run(env, tmp_path, blocked)
    assert rc != 0 and 'reported' in out, out
    assert 'a step after it failed: write the list of what belongs together' in out


# ---------------------------------------------------------------------------------------------------------------------
# Finding 7: rollback restores the newest backup OLDER than the update snapshot
# ---------------------------------------------------------------------------------------------------------------------

def _utc(ts):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))


def _rollback_stack(env, tmp_path, ages_days, snapshot_age_days):
    base = tmp_path / 'backup'
    (base / 'localhost' / 'appdata').mkdir(parents=True)
    now = time.time()
    for i, age in enumerate(ages_days):
        path = make_tar(base / 'localhost' / 'appdata' / ('localhost_appdata_auth_2026-12-01_00000%d.tar.gz' % i),
                        ['opt/auth/v%d' % i])
        os.utime(path, (now - age * 86400, now - age * 86400))
    staging = tmp_path / 'staging'
    staging.mkdir()
    tasks = [include('tasks/restore/rollback_restore_stack.yaml', _rollback_stack='auth'),
             debug('USED={{ _rollback_backups_used | to_json }}')]
    return env.run(tasks, play_vars={'backup_base_dir': str(base), 'backup_tmp_dir': str(staging)},
                   extra={'rollback_snapshot': {'timestamp': _utc(now - snapshot_age_days * 86400),
                                                'containers': {}},
                          '_snapshot_ts_map': {'auth': _utc(now - snapshot_age_days * 86400)}},
                   real_apps=True)


def test_rollback_stack_picks_newest_backup_before_snapshot(env, tmp_path):
    # backups 5 days, 2 days and 1 hour old; the update (snapshot) ran 1 day ago
    rc, out = _rollback_stack(env, tmp_path, [5, 2, 1 / 24], 1)
    assert rc == 0, out
    restored = sorted(str(p.relative_to(env.root)) for p in env.root.rglob('*') if p.is_file())
    assert restored == ['opt/auth/v1'], restored    # the 2-day-old one, not the newer post-update one
    assert 'localhost_appdata_auth_2026-12-01_000001.tar.gz (2.0 days old, 1.0 days before the update)' in out, out


def test_rollback_stack_fails_without_an_older_backup(env, tmp_path):
    rc, out = _rollback_stack(env, tmp_path, [0.5, 0.1], 1)
    assert rc != 0, out
    assert 'older than its rollback snapshot' in out, out
    assert not any(p.is_file() for p in env.root.rglob('*'))


def test_rollback_dbs_pick_dump_before_snapshot(env, tmp_path):
    base = tmp_path / 'backup'
    (base / 'localhost' / 'database').mkdir(parents=True)
    now = time.time()
    name_of = 'localhost_database_postgres.authentik_2026-12-0%d_020000.sql.gz'
    for name, age in ((name_of % 1, 8), (name_of % 7, 2), (name_of % 9, 0.1)):
        p = base / 'localhost' / 'database' / name
        p.write_bytes(gzip.compress(('-- %s\n' % name).encode() * 20 + b'-- dump complete\n'))
        os.utime(p, (now - age * 86400, now - age * 86400))
    staging = tmp_path / 'staging'
    staging.mkdir()
    dep = {'key': 'authentik', 'value': APPS['authentik']}
    server = playbook_task('rollback_docker.yaml', 'Restore auto-detected DB dumps')['vars']
    tasks = [include('tasks/restore/rollback_restore_dbs.yaml', _db_dep=dep, **server),
             debug('USED={{ _rollback_backups_used | to_json }}')]
    rc, out = env.run(tasks, gather=True, play_vars={'backup_base_dir': str(base), 'backup_tmp_dir': str(staging)},
                      extra={'rollback_snapshot': {'timestamp': _utc(now - 86400), 'containers': {}},
                             '_snapshot_ts_map': {'auth': _utc(now - 86400)}, **DB_PASSWORDS,
                             'vault_db_host_primary': 'localhost', 'vault_domain_ext': 'placeholder',
                             'skip_pre_backup': True},
                      env={'DUMP_MODE': 'ok'}, vars_files=DB_SERVERS)
    assert rc == 0, out
    restored = [c for c in env.docker_calls() if c['argv'][0] == 'cp']
    assert len(restored) == 1 and name_of % 7 in restored[0]['content_head'], restored
    assert name_of % 7 + ' (2.0 days old, 1.0 days before the update)' in out, out


# ---------------------------------------------------------------------------------------------------------------------
# The database part of tasks/restore/restore_and_deploy.yaml (the restore test of a whole VM), with a stub docker
# ---------------------------------------------------------------------------------------------------------------------

def test_vm_restore_sends_each_dump_to_its_own_server(env, tmp_path):
    dumps = {}
    for name in ('semaphore', 'authentik', 'mealie'):
        dumps[name] = str(tmp_path / ('%s.sql.gz' % name))
        Path(dumps[name]).write_bytes(gzip.compress(('-- %s\n' % name).encode() * 20 + b'-- dump complete\n'))
    roles = tmp_path / 'roles.sql.gz'
    roles.write_bytes(gzip.compress(b'CREATE ROLE zipline;\n' * 20))
    staging = str(tmp_path / 'staging')
    wanted = ['Wait for the database servers', 'Create DB restore staging directory',
              'Restore the databases of each server']
    pipeline = {t['name']: t for t in yaml.safe_load((ROOT / 'tasks/restore/restore_and_deploy.yaml').read_text())}
    tasks = [json.loads(json.dumps(pipeline[n]).replace('/tmp/db_restore_staging', staging)) for n in wanted]
    # semaphore is on MariaDB, the others on the primary PostgreSQL; mealie has no dump (allow_missing), so no item
    facts = {'_db_archive_map': {n: dumps[n] for n in ('semaphore', 'authentik')},
             '_db_restore_servers': ['db_primary_mariadb', 'db_primary_postgres'],
             '_db_roles_map': {'postgres': str(roles)}}
    rc, out = env.run([{'ansible.builtin.set_fact': facts}, *tasks],
                      extra={'app_definitions': APPS, **DB_PASSWORDS}, vars_files=DB_SERVERS)
    assert rc == 0, out
    copied = [(c['argv'][-1].split(':')[0], c['content_head']) for c in env.docker_calls() if c['argv'][0] == 'cp']
    assert {(where, name) for where, head in copied for name in ('semaphore', 'authentik', 'zipline') if name in head} == {
        ('mariadb', 'semaphore'), ('postgres', 'authentik'), ('postgres', 'zipline')}, copied


# ---------------------------------------------------------------------------------------------------------------------
# Finding 8: offline retention (backup_offline.yaml) — keep newest N, no mirrored deletes, source guard
# ---------------------------------------------------------------------------------------------------------------------

RETENTION_TASKS = ['Find all backup files (ranks each backup by age)',
                   'Find all files older than {{ synology_cleanup_age }}',
                   'Select old files to delete, keeping the newest copies of each backup — keep '
                   '{{ synology_keep_newest | default(4) }}',
                   'Remove old files except the newest copies — older than {{ synology_cleanup_age }}']


def test_offline_retention_keeps_newest_per_backup(env, tmp_path):
    """A scratch Backup share with mixed ages: the real find + filter + delete tasks of the offline backup."""
    share = tmp_path / 'Backup'
    now = time.time()
    weekly = list(range(0, 70, 7))                      # 0, 7, ..., 63 days old
    layout = {
        # (dir, name prefix, suffix, ages in days)
        'stack, 10 weekly copies': ('core/appdata', 'core_appdata_auth_', '.tar.gz', weekly),
        # one group per host, kind and name, also when several share a directory
        'other host, same stack': ('apps/appdata', 'apps_appdata_auth_', '.tar.gz', weekly[:6]),
        'host appdata': ('redemption/appdata', 'redemption_appdata_docker_run_', '.tar.gz', weekly[:6]),
        'host config': ('redemption/config', 'redemption_config_unraid_os_', '.tar.gz', weekly[:6]),
        'db authentik': ('core/database', 'core_database_postgres.authentik_', '.sql.gz', weekly[:6]),
        'db mealie': ('core/database', 'core_database_postgres.mealie_', '.sql.gz', weekly[:6]),
        # a job that stopped: every copy is past the age limit
        'stopped job': ('core/appdata', 'core_appdata_oldapp_', '.tar.gz', [100 + a for a in weekly[:6]]),
    }
    for d, prefix, suffix, ages in layout.values():
        (share / d).mkdir(parents=True, exist_ok=True)
        for age in ages:
            mtime = now - age * 86400 - 3600
            p = share / d / (prefix + time.strftime('%Y-%m-%d_%H%M%S', time.gmtime(mtime)) + suffix)
            p.write_text('x')
            os.utime(p, (mtime, mtime))
    tasks = [playbook_task('tasks/backup/offline_retention.yaml', n) for n in RETENTION_TASKS]
    rc, out = env.run(tasks, play_vars={'synology_backup_path': str(share), 'synology_cleanup_age': '31d',
                                        'synology_keep_newest': 4})
    assert rc == 0, out

    def left(prefix):
        return sorted(p.name for p in share.rglob(prefix + '*'))
    # active backups: everything newer than 31 days stays (0..28 days: 5 copies), older copies go
    assert {prefix: len(left(prefix)) for _d, prefix, _s, _a in layout.values()} == dict(
        {prefix: 5 for _d, prefix, _s, _a in layout.values()}, core_appdata_oldapp_=4)
    # the stopped job: all 6 copies are 100+ days old; the newest 4 are kept instead of losing all of them
    kept = left('core_appdata_oldapp_')
    newest4 = sorted(time.strftime('%Y-%m-%d_%H%M%S', time.gmtime(now - (100 + a) * 86400 - 3600))
                     for a in weekly[:4])
    assert [n[len('core_appdata_oldapp_'):-len('.tar.gz')] for n in kept] == newest4


def _rsync(env, tmp_path, src_files, dest_files):
    src_base = tmp_path / 'user'
    mount = tmp_path / 'mnt'
    (src_base / 'Data').mkdir(parents=True)
    (mount / 'Data').mkdir(parents=True)
    for f in src_files:
        (src_base / 'Data' / f).write_text('new ' + f)
    for f in dest_files:
        (mount / 'Data' / f).write_text('old ' + f)
    task = playbook_task('tasks/backup/offline_sync.yaml', 'Rsync share to Synology')
    task.pop('loop', None)
    task['loop'] = ['Data']
    tasks = [task, debug('RCS={{ _rsync_results.results | map(attribute="rc") | list }}')]
    rc, out = env.run(tasks, gather=True,
                      play_vars={'_mount_point': str(mount), 'synology_sync_min_ratio': 0.5,
                                 'backup_definitions': {'src_base_path': str(src_base) + '/', 'shares': ['Data'],
                                                        'exclude': []}})
    return rc, out, src_base, mount


def test_offline_sync_moves_deletions_aside(env, tmp_path):
    rc, out, src, mount = _rsync(env, tmp_path, ['a', 'b', 'c'], ['a', 'b', 'c', 'gone'])
    assert rc == 0, out
    assert 'RCS=[0]' in out, out
    assert sorted(p.name for p in (mount / 'Data').iterdir()) == ['a', 'b', 'c']
    kept = list((mount / 'deleted').rglob('gone'))
    assert len(kept) == 1 and kept[0].parent.name == 'Data', kept      # deleted/<date>/Data/gone
    assert kept[0].read_text() == 'old gone'


@pytest.mark.parametrize('src,dest', [([], ['a', 'b']), (['a'], ['a', 'b', 'c', 'd', 'e'])])
def test_offline_sync_guard_refuses_empty_or_shrunken_source(env, tmp_path, src, dest):
    rc, out, src_base, mount = _rsync(env, tmp_path, src, dest)
    assert 'RCS=[3]' in out, out
    assert 'GUARD:' in out, out
    assert sorted(p.name for p in (mount / 'Data').iterdir()) == sorted(dest)    # offline copy untouched
    assert not (mount / 'deleted').exists()


def test_offline_deleted_area_pruned_by_age(env, tmp_path):
    mount = tmp_path / 'mnt'
    for name in ('2020-01-01', '2099-01-01'):
        (mount / 'deleted' / name / 'Data').mkdir(parents=True)
    task = playbook_task('tasks/backup/offline_sync.yaml',
                         'Prune the offline deleted/ area — days kept {{ synology_deleted_retention_days | default(90) }}')
    rc, out = env.run([task], play_vars={'_mount_point': str(mount), 'synology_deleted_retention_days': 90})
    assert rc == 0, out
    assert sorted(p.name for p in (mount / 'deleted').iterdir()) == ['2099-01-01']


def test_offline_shutdown_check_does_not_skip_always():
    task = playbook_task('tasks/backup/synology_off.yaml', 'Verify Synology has shut down')
    assert task['failed_when'] is False
    assert playbook_task('backup_offline.yaml', 'Fail play if the Synology did not shut down')


# ---------------------------------------------------------------------------------------------------------------------
# Medium: verify picks by subtype, fails stale archives, and the per-stack extract failed_when sees tar's rc
# ---------------------------------------------------------------------------------------------------------------------

VERIFY_ARCHIVES = 'tasks/restore/verify_archives.yaml'


def taskfile_task(path, name):
    """The task called `name` in the task file `path` (top level), as a dict ready to drop into a test play."""
    for t in yaml.safe_load((ROOT / path).read_text()):
        if t.get('name') == name:
            return dict(t)
    raise AssertionError('task %r not found in %s' % (name, path))


def test_verify_stack_extract_failure_is_detected(env, tmp_path):
    bad = tmp_path / 'backup_auth_appdata_2026-12-09.tar.gz'
    good = make_tar(tmp_path / 'good.tar.gz', ['opt/stacks/auth/f%d' % i for i in range(50)])
    bad.write_bytes(good.read_bytes()[:len(good.read_bytes()) // 2])     # truncated: tar exits 2
    task = taskfile_task(VERIFY_ARCHIVES, 'Extract archives to staging — {{ _verify_label }}')
    staging = tmp_path / 'tmp' / 'verify_staging_localhost_auth'
    staging.mkdir(parents=True)
    rc, out = env.run([task], play_vars={'backup_base_dir': str(tmp_path), '_verify_label': 'per-stack',
                                         '_verify_family': [{'item': 'auth', 'stdout': str(bad), 'rc': 0}]},
                      env={'TAR_PASSTHROUGH': '1'})
    assert rc != 0, out


# The two archive families tasks/restore/verify_job.yaml verifies through tasks/restore/verify_archives.yaml (plan P6-5):
# the include's own vars, read from that file, so the test runs what it passes.
VERIFY_JOB = 'tasks/restore/verify_job.yaml'


def _verify_family_include(name):
    task = playbook_task(VERIFY_JOB, name)
    assert task['ansible.builtin.include_tasks'] == VERIFY_ARCHIVES
    return {'name': name, 'ansible.builtin.include_tasks': VERIFY_ARCHIVES, 'vars': task['vars']}


def _family_archive(tmp_path, family, name, date='2026-12-05'):
    kind = 'appdata' if family == 'per-stack' else 'game'
    return tmp_path / 'localhost' / kind / ('localhost_%s_%s_%s_030000.tar.gz' % (kind, name, date))


def _verify_family_layout(tmp_path, family):
    """Fixture archives for `family`: names a (old + new archive), b (one), c (none). Returns the play vars."""
    now = time.time()
    if family == 'per-stack':
        play_vars = {'_verify_stacks': ['a', 'b', 'c'], 'stacks_base_path': '/opt/stacks'}
    else:
        play_vars = {'_amp_verify_instances': ['a', 'b', 'c']}
    for name, date, files, age in (('a', '2026-12-01', ['x/1'], 5),
                                   ('a', '2026-12-05', ['x/1', 'x/2', 'opt/stacks/a/docker-compose.yaml'], 1),
                                   ('b', '2026-12-05', ['y/1', 'opt/stacks/b/docker-compose.yaml'], 1)):
        p = _family_archive(tmp_path, family, name, date)
        p.parent.mkdir(parents=True, exist_ok=True)
        make_tar(p, files)
        os.utime(p, (now - age * 86400, now - age * 86400))
    (tmp_path / 'tmp').mkdir()
    return play_vars


@pytest.mark.parametrize('family,include', [('per-stack', 'Verify per-stack config archives'),
                                            ('AMP instance', 'Verify AMP instance config archives')])
def test_verify_family_newest_archive_per_name(env, tmp_path, family, include):
    play_vars = _verify_family_layout(tmp_path, family)
    rc, out = env.run([_verify_family_include(include),
                       debug('RESULT={{ combined_results | to_json }}'),
                       debug('PATHS={{ _verify_archives | map(attribute="stdout") | map("basename") | list | to_json }}')],
                      play_vars=dict(play_vars, backup_base_dir=str(tmp_path), combined_results=[]),
                      env={'TAR_PASSTHROUGH': '1'})
    assert rc == 0, out
    files = [_family_archive(tmp_path, family, n).name for n in 'ab']     # the newest of a; c has none
    result = [(r['db_name'], r['source_file'], r['table_count'], r['status'], r['problem'])
              for r in _json_msg(out, 'RESULT=')]
    # c: every defined stack needs a backup; an AMP instance made since the last backup is skipped
    missing = [('c', 'none', '0', 'failed', 'no backup found')] if family == 'per-stack' else []
    assert result == [('a', files[0], '3', 'success', ''), ('b', files[1], '2', 'success', '')] + missing
    assert _json_msg(out, 'PATHS=') == files, 'the age check sees exactly the verified archives'
    assert sorted(os.listdir(tmp_path / 'tmp')) == [], 'staging dirs are removed'


@pytest.mark.parametrize('family,include', [('per-stack', 'Verify per-stack config archives'),
                                            ('AMP instance', 'Verify AMP instance config archives')])
def test_verify_family_zero_file_archive_fails(env, tmp_path, family, include):
    """An archive that extracts no files fails (both copies used to set status to a literal '{{ ... }}' string)."""
    play_vars = _verify_family_layout(tmp_path, family)
    make_tar(_family_archive(tmp_path, family, 'b'), [])
    rc, out = env.run([_verify_family_include(include), debug('RESULT={{ combined_results | to_json }}')],
                      play_vars=dict(play_vars, backup_base_dir=str(tmp_path), combined_results=[]),
                      env={'TAR_PASSTHROUGH': '1'})
    assert rc == 0, out
    result = {r['db_name']: (r['status'], r['table_count'], r['problem']) for r in _json_msg(out, 'RESULT=')}
    assert result['a'] == ('success', '3', '') and result['b'] == ('failed', '0', 'the archive is empty'), result


def test_verify_stack_archive_without_its_compose_file_fails(env, tmp_path):
    """Every stack archive missed its compose dir until 2026-12-27, and every verify passed them."""
    play_vars = _verify_family_layout(tmp_path, 'per-stack')
    make_tar(_family_archive(tmp_path, 'per-stack', 'b'), ['opt/b/data', 'opt/stacks/a/docker-compose.yaml'])
    rc, out = env.run([_verify_family_include('Verify per-stack config archives'),
                       debug('RESULT={{ combined_results | to_json }}')],
                      play_vars=dict(play_vars, backup_base_dir=str(tmp_path), combined_results=[]),
                      env={'TAR_PASSTHROUGH': '1'})
    assert rc == 0, out
    result = {r['db_name']: (r['status'], r['problem']) for r in _json_msg(out, 'RESULT=')}
    assert result['a'] == ('success', '') and result['b'] == ('failed', 'no compose file in the archive'), result


@pytest.mark.parametrize('family,include,msg', [
    ('per-stack', 'Verify per-stack config archives', 'No per-stack backup archives found for localhost'),
    ('AMP instance', 'Verify AMP instance config archives', 'No AMP instance backup archives found for localhost')])
def test_verify_family_without_archives_fails(env, tmp_path, family, include, msg):
    play_vars = {'_verify_stacks': ['a']} if family == 'per-stack' else {'_amp_verify_instances': ['a']}
    rc, out = env.run([_verify_family_include(include)],
                      play_vars=dict(play_vars, backup_base_dir=str(tmp_path), combined_results=[]))
    assert rc != 0 and msg in out, out


def test_verify_marks_stale_archives(env, tmp_path):
    now = time.time()
    fresh = tmp_path / 'core_appdata_auth_2026-12-08_030000.tar.gz'
    old = tmp_path / 'apps_appdata_apps_2026-11-20_030000.tar.gz'
    for p, age in ((fresh, 1), (old, 19)):
        p.write_text('x')
        os.utime(p, (now - age * 86400, now - age * 86400))
    names = ['Collect verified backup paths for the age check',
             'Find backups older than the age limit — days {{ verify_max_age_days | default(8) }}',
             'Mark stale backups as failed', 'Apply age check to verification results']
    tasks = [playbook_task(VERIFY_JOB, n) for n in names]
    tasks.append(debug('RESULT={{ combined_results | to_json }}'))
    rows = [{'db_name': 'auth', 'source_file': fresh.name, 'table_count': '3', 'status': 'success'},
            {'db_name': 'apps', 'source_file': old.name, 'table_count': '5', 'status': 'success'}]
    rc, out = env.run(tasks, play_vars={
        'combined_results': rows,
        '_verify_archives': [{'item': 'auth', 'stdout': str(fresh)}, {'item': 'apps', 'stdout': str(old)}]})
    assert rc == 0, out
    result = _json_msg(out, 'RESULT=')
    assert {r['db_name']: r['status'] for r in result} == {'auth': 'success', 'apps': 'failed'}
    assert [r.get('stale', False) for r in result] == [False, True]


def test_monolithic_restore_globs_by_subtype():
    text = (ROOT / 'tasks/restore/restore_monolithic.yaml').read_text()
    assert 'backup_latest(backup_subtype, config_file, host=inventory_hostname' in text and 'date=restore_date' in text
    assert "_restore_extract_root: \"{{ '/' if _restore_in_place" in text

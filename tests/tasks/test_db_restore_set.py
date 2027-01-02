"""tasks/db/db_restore_set.yaml: the one copy of "restore a set of databases" that every restore path uses.

Run for real under the stub `docker` of test_backup_restore_tasks.py: the order (safety dump, roles, databases, count),
that each dump reaches the right database, and what is left behind when a restore fails.
"""
import gzip
import json
import re
from pathlib import Path

import pytest
import yaml

from test_backup_restore_tasks import Env, PLAYBOOK_BIN, debug, include  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
needs_ansible = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

POSTGRES = {'db_container_name': 'postgres', 'db_username': 'postgres', 'db_password': 'pw', 'is_postgres': True,
            'is_mariadb': False}
MARIADB = {'db_container_name': 'mariadb', 'db_username': 'root', 'db_password': 'pw', 'is_postgres': False,
           'is_mariadb': True}
ACCOUNTS = b"""GRANT USAGE ON *.* TO `semaphore`@`%` IDENTIFIED BY PASSWORD '*AB';
GRANT ALL PRIVILEGES ON `semaphore`.* TO `semaphore`@`%`;
GRANT USAGE ON *.* TO `old`@`%` IDENTIFIED BY PASSWORD '*CD';
"""


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def restore(env, tmp_path, server, names, *, roles=False, safety=True, extra=None, environment=None):
    share, run, keep = (tmp_path / d for d in ('share', 'run', 'keep'))
    for d in (share, run, keep):
        d.mkdir()
    dumps = {}
    for name in names:
        path = share / ('core_database_%s.%s_2026-12-29_001500.sql.gz' % (server['db_container_name'], name))
        path.write_bytes(gzip.compress(('-- dump of %s\n' % name).encode() * 20 + b'-- dump complete\n'))
        dumps[name] = str(path)
    set_vars = {'_set_server': server, '_set_dumps': dumps, '_set_dir': str(run) + '/'}
    if safety:
        set_vars['_set_safety_dir'] = str(keep)
    if roles:
        path = share / ('core_dbroles_%s_2026-12-29_001500.sql.gz' % server['db_container_name'])
        path.write_bytes(gzip.compress(b'CREATE ROLE zipline;\n' * 20 if server['is_postgres'] else ACCOUNTS))
        set_vars['_set_roles'] = str(path)
    rc, out = env.run([include('tasks/db/db_restore_set.yaml', **set_vars),
                       debug('COUNTS={{ _db_count_results | default({}) | to_json }}')],
                      extra=extra, env=environment)
    return rc, out, keep, run


def steps(env):
    """What reached the containers, in order: dump <db>, copy <what>, count <db>."""
    out = []
    for call in env.docker_calls():
        argv = ' '.join(call['argv'])
        if call['argv'][0] == 'cp':
            head = call['content_head']
            out.append('copy ' + ('roles' if 'CREATE ROLE' in head else re.search(r'dump of (\w+)', head).group(1)))
        elif 'pg_dump' in call['argv']:
            out.append('dump ' + call['argv'][call['argv'].index('pg_dump') + 1])
        elif 'mysqldump' in call['argv']:
            out.append('dump ' + call['argv'][-1])
        elif argv == 'accounts':
            out.append('accounts')
        elif 'information_schema.tables' in argv and 'DROP' not in argv and 'mysql.user' not in argv:
            out.append('count')
    return out


@needs_ansible
def test_postgres_order(env, tmp_path):
    rc, out, keep, run = restore(env, tmp_path, POSTGRES, ['authentik', 'zipline'], roles=True)
    assert rc == 0, out
    assert steps(env) == ['dump authentik', 'dump zipline', 'copy roles', 'copy authentik', 'copy zipline',
                          'count', 'count'], env.docker_calls()
    kept = sorted(p.name for p in keep.iterdir())
    assert [k.split('_2')[0] for k in kept] == ['pre_restore_authentik', 'pre_restore_zipline'], kept
    assert {oct(p.stat().st_mode & 0o777) for p in run.iterdir()} == {'0o600'}
    assert set(json.loads(re.search(r'COUNTS=(\{.*\})', out).group(1).replace('\\"', '"'))) == {'authentik', 'zipline'}


@needs_ansible
def test_mariadb_gets_its_missing_accounts_after_the_databases(env, tmp_path):
    rc, out, keep, _ = restore(env, tmp_path, MARIADB, ['semaphore'], roles=True, safety=False,
                               environment={'MARIADB_THERE': 'account root@%\naccount old@%\ntable semaphore.'})
    assert rc == 0, out
    assert steps(env) == ['copy semaphore', 'accounts', 'count'], env.docker_calls()
    assert list(keep.iterdir()) == []
    sql = next(c['sql'] for c in env.docker_calls() if c['argv'] == ['accounts'])
    assert sql.strip().splitlines() == ACCOUNTS.decode().splitlines()[:2]      # `old` keeps its password
    assert 'Accounts created: semaphore@%.' in out and '*AB' not in out, out


@needs_ansible
def test_no_account_is_touched_when_all_are_there(env, tmp_path):
    rc, out, _, _ = restore(env, tmp_path, MARIADB, ['semaphore'], roles=True, safety=False,
                            environment={'MARIADB_THERE': 'account semaphore@%\naccount old@%\ntable semaphore.'})
    assert rc == 0 and 'Accounts created: none.' in out, out
    assert steps(env) == ['copy semaphore', 'count'], env.docker_calls()


@needs_ansible
def test_a_database_that_reads_another_comes_last(env, tmp_path):
    server = dict(MARIADB, restore_last=['ansible_logging'])
    rc, out, _, _ = restore(env, tmp_path, server, ['ansible_logging', 'filerun', 'semaphore'], safety=False)
    assert rc == 0, out
    assert steps(env)[:3] == ['copy filerun', 'copy semaphore', 'copy ansible_logging'], env.docker_calls()


@needs_ansible
def test_no_restore_without_its_safety_dump(env, tmp_path):
    rc, out, _, _ = restore(env, tmp_path, POSTGRES, ['authentik', 'zipline'], roles=True,
                            environment={'DUMP_FAIL_DB': 'zipline'})
    assert rc != 0 and "Dump database 'zipline' failed" in out, out
    assert steps(env) == ['dump authentik', 'dump zipline'], env.docker_calls()


@needs_ansible
@pytest.mark.parametrize('server', [POSTGRES, MARIADB], ids=['postgres', 'mariadb'])
def test_a_database_the_server_does_not_have_yet_needs_no_safety_dump(env, tmp_path, server):
    """A core built from code has empty servers: the dump of what is not there ended every restore onto it."""
    rc, out, keep, _ = restore(env, tmp_path, server, ['authentik', 'zipline'], environment={'DATABASES_THERE': 'authentik'})
    assert rc == 0, out
    assert steps(env)[:3] == ['dump authentik', 'copy authentik', 'copy zipline'], env.docker_calls()
    assert [p.name.split('_2')[0] for p in keep.iterdir()] == ['pre_restore_authentik']
    assert 'New on this server, nothing to save: zipline' in out, out


@needs_ansible
def test_a_server_that_cannot_say_what_it_has_is_not_an_empty_one(env, tmp_path):
    rc, out, _, _ = restore(env, tmp_path, POSTGRES, ['authentik'], environment={'LIST_FAIL': '1'})
    assert rc != 0 and steps(env) == [], out


@needs_ansible
def test_a_failed_restore_stops_and_keeps_the_safety_dumps(env, tmp_path):
    rc, out, keep, _ = restore(env, tmp_path, POSTGRES, ['authentik', 'zipline'], environment={'RESTORE_FAIL': '1'})
    assert rc != 0 and "Restore database 'authentik' failed" in out, out
    assert steps(env) == ['dump authentik', 'dump zipline', 'copy authentik'], env.docker_calls()
    assert len(list(keep.iterdir())) == 2


@needs_ansible
@pytest.mark.parametrize('server,environment,changed', [
    (POSTGRES, {}, ['authentik', 'zipline']),
    (POSTGRES, {'RESTORE_FAIL': '1'}, []),                    # rolled back
    (MARIADB, {'RESTORE_FAIL': '1'}, ['authentik']),          # emptied, then the load failed
    (MARIADB, {'DUMP_FAIL_DB': 'zipline'}, []),
], ids=['restored', 'postgres-rolled-back', 'mariadb-emptied', 'no-safety-dump'])
def test_which_databases_no_longer_hold_what_they_held(env, tmp_path, server, environment, changed):
    (tmp_path / 'share').mkdir()
    (tmp_path / 'run').mkdir()
    dumps = {}
    for name in ('authentik', 'zipline'):
        dumps[name] = str(tmp_path / 'share' / name)
        Path(dumps[name]).write_bytes(gzip.compress(('-- dump of %s\n-- dump complete\n' % name).encode()))
    rc, out = env.run([{'block': [include('tasks/db/db_restore_set.yaml', _set_server=server, _set_dumps=dumps,
                                          _set_dir=str(tmp_path / 'run'), _set_safety_dir=str(tmp_path))],
                        'rescue': [debug('it failed')]},
                       debug('CHANGED={{ _db_changed | join(",") }}.')], env=environment)
    assert rc == 0 and 'CHANGED=%s.' % ','.join(changed) in out, out


@needs_ansible
def test_nothing_to_restore_does_nothing(env, tmp_path):
    rc, out, _, _ = restore(env, tmp_path, POSTGRES, [], roles=True)
    assert rc == 0 and env.docker_calls() == [], out


@needs_ansible
def test_a_restored_database_goes_to_the_login_of_its_app(env, tmp_path):
    """A backup from before the app had its own login gives everything to the superuser."""
    (env.dir / 'files').symlink_to(ROOT / 'files')
    apps = {'authentik': {'db_config': 'pg', 'db_names': ['authentik'], 'db_user': 'authentik', 'db_password': "it's"},
            'zipline': {'db_config': 'pg', 'db_names': ['zipline']}}
    rc, out, _, _ = restore(env, tmp_path, POSTGRES, ['authentik', 'zipline'], safety=False,
                            extra={'app_definitions': apps, 'db_servers': {'pg': POSTGRES}})
    assert rc == 0 and "it's" not in out, out
    given = [c for c in env.docker_calls() if c['argv'] == ['login']]
    assert [c['database'] for c in given] == ['authentik']
    assert {'login=authentik', 'database=authentik'} <= set(given[0]['set'])
    assert given[0]['sql'].startswith("\\set password 'it''s'\n") and 'ALTER ROLE' in given[0]['sql']
    assert "it's" not in json.dumps([c['argv'] for c in env.docker_calls()])


def _task(path, name):
    def walk(node):
        if isinstance(node, list):
            for n in node:
                yield from walk(n)
        elif isinstance(node, dict):
            if node.get('name') == name:
                yield node
            for n in node.values():
                yield from walk(n)
    return next(walk(yaml.safe_load((ROOT / path).read_text())))


# What each caller has at that point. The rollback and the VM restore run in test_backup_restore_tasks.py, the restore of
# one app in test_restore_one_app.py.
@needs_ansible
@pytest.mark.parametrize('path,name,known', [
    ('restore_databases.yaml', 'Restore the databases',
     {'db_server': POSTGRES, 'db_container_name': 'postgres', '_da_db_map': {'zipline': 'DUMP'},
      '_da_roles_map': {'postgres': 'ROLES'}, '_restore_run_dir': 'RUN', 'backup_tmp_dir': 'KEEP'}),
    ('restore_databases.yaml', 'Restore the databases',       # allow_missing named the roles file
     {'db_server': POSTGRES, 'db_container_name': 'postgres', '_da_db_map': {'zipline': 'DUMP'},
      '_da_roles_map': {}, '_restore_run_dir': 'RUN', 'backup_tmp_dir': 'KEEP'}),
    ('tasks/restore/restore_app_step.yaml', 'Restore the databases on the test VM — {{ _test_app }}',
     {'_db_server': POSTGRES, '_test_app': 'x', '_cur_db_names': ['zipline'],
      '_db_archive_map': {'zipline': 'DUMP', 'other': 'nowhere'}, '_db_roles_map': {'postgres': 'ROLES'}}),
], ids=['databases', 'databases-no-roles', 'app-step'])
def test_what_each_caller_hands_over(env, tmp_path, path, name, known):
    (tmp_path / 'run').mkdir()
    (tmp_path / 'keep').mkdir()
    dump, roles = tmp_path / 'dump.sql.gz', tmp_path / 'roles.sql.gz'
    dump.write_bytes(gzip.compress(b'-- dump of zipline\n' * 20 + b'-- dump complete\n'))
    roles.write_bytes(gzip.compress(b'CREATE ROLE zipline;\n' * 20))

    def real(node):
        text = json.dumps(node)
        for word, value in (('DUMP', dump), ('ROLES', roles), ('RUN', tmp_path / 'run'), ('KEEP', tmp_path / 'keep'),
                            ('/tmp/restore_{{ _test_app }}', tmp_path / 'run')):
            text = text.replace(word, str(value))
        return json.loads(text)
    known = real(known)
    rc, out = env.run([{'ansible.builtin.set_fact': known}, real(_task(path, name))])
    assert rc == 0, out
    safety = 'step' not in path
    assert steps(env) == (['dump zipline'] if safety else []) + (
        ['copy roles'] if str(roles) in json.dumps(known) else []) + ['copy zipline', 'count'], env.docker_calls()
    assert len(list((tmp_path / 'keep').iterdir())) == (1 if safety else 0)


def test_no_restore_path_has_its_own_copy():
    """Only the set (and the weekly verify, which restores into a throw-away database) calls the single steps."""
    def included(node):
        if isinstance(node, list):
            for n in node:
                yield from included(n)
        elif isinstance(node, dict):
            inc = node.get('ansible.builtin.include_tasks')
            yield inc.get('file') if isinstance(inc, dict) else inc
            for n in node.values():
                yield from included(n)
    users = {}
    for path in [*ROOT.glob('*.yaml'), *(ROOT / 'tasks').rglob('*.yaml')]:
        for target in included(yaml.safe_load(path.read_text())):
            users.setdefault(target, set()).add(str(path.relative_to(ROOT)))
    assert users['tasks/db/db_restore.yaml'] == {'tasks/db/db_restore_set.yaml',
                                                  'tasks/restore/verify_databases.yaml'}
    for single in ('tasks/db/db_restore_pg_roles.yaml', 'tasks/db/db_restore_accounts.yaml',
                   'tasks/restore/pre_restore_safety_dump.yaml'):
        assert users[single] == {'tasks/db/db_restore_set.yaml'}
    assert users['tasks/db/db_restore_set.yaml'] == {
        'restore_databases.yaml', 'tasks/restore/restore_and_deploy.yaml', 'tasks/restore/restore_app_step.yaml',
        'tasks/restore/restore_one_app.yaml', 'tasks/restore/rollback_restore_dbs.yaml'}

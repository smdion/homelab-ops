"""tasks/db/db_dump_pg_roles.yaml and db_restore_pg_roles.yaml, run for real under the stub `docker` of
test_backup_restore_tasks.py: the dump writes idempotent roles SQL (gzip, 0600, no superuser), a failed query never
replaces the previous file, and the restore runs psql -f with ON_ERROR_STOP=1 and cleans up.
"""
import gzip
import json
import os
import stat

import pytest

from test_backup_restore_tasks import Env, PLAYBOOK_BIN, include  # noqa: F401

pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

FAKE_HASH = 'SCRAM-SHA-256$4096:c2FsdA==$c3RvcmVk:c2VydmVy'   # shape only
ROLES = [
    {'rolname': 'postgres', 'rolsuper': True, 'rolinherit': True, 'rolcreaterole': True, 'rolcreatedb': True,
     'rolcanlogin': True, 'rolreplication': True, 'rolbypassrls': True, 'rolconnlimit': -1, 'rolvaliduntil': None,
     'rolpassword': FAKE_HASH, 'member_of': []},
    {'rolname': 'zipline', 'rolsuper': False, 'rolinherit': True, 'rolcreaterole': False, 'rolcreatedb': False,
     'rolcanlogin': True, 'rolreplication': False, 'rolbypassrls': False, 'rolconnlimit': -1, 'rolvaliduntil': None,
     'rolpassword': FAKE_HASH, 'member_of': []},
]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def dump(env, dest, extra_env=None):
    return env.run([include('tasks/db/db_dump_pg_roles.yaml', _db_container='postgres', _db_username='postgres',
                            _db_dest_file=str(dest))],
                   env=dict({'PG_ROLES_JSON': json.dumps(ROLES)}, **(extra_env or {})))


def test_dump_writes_idempotent_sql_without_the_superuser(env, tmp_path):
    dest = tmp_path / 'pg_roles_postgres_2026-12-23.sql.gz'
    rc, out = dump(env, dest)
    assert rc == 0, out
    sql = gzip.open(dest).read().decode()
    assert 'CREATE ROLE "zipline"' in sql and 'IF NOT EXISTS' in sql
    assert 'CREATE ROLE "postgres"' not in sql
    assert stat.S_IMODE(os.stat(dest).st_mode) == 0o600
    assert not list(tmp_path.glob('*.partial*')), list(tmp_path.iterdir())     # temp files gone
    assert '1 role(s) zipline' in out, out
    assert FAKE_HASH not in out, 'the hash must never reach the log'


def test_failed_query_keeps_the_previous_file(env, tmp_path):
    dest = tmp_path / 'pg_roles_postgres_2026-12-23.sql.gz'
    with gzip.open(dest, 'wb') as f:
        f.write(b'-- previous good file\n')
    rc, out = dump(env, dest, {'ROLES_FAIL': '1'})
    assert rc != 0, out
    assert gzip.open(dest).read() == b'-- previous good file\n'


def test_restore_applies_the_file_with_on_error_stop(env, tmp_path):
    dest = tmp_path / 'pg_roles_postgres_2026-12-23.sql.gz'
    rc, out = dump(env, dest)
    assert rc == 0, out
    rc, out = env.run([include('tasks/db/db_restore_pg_roles.yaml', _db_container='postgres',
                               _db_username='postgres', _db_source_file=str(dest))])
    assert rc == 0, out
    calls = [json.loads(line) for line in open(env.docker_log)]
    psql = [c for c in calls if 'psql' in c['argv'] and '-f' in c['argv']]
    assert psql and 'ON_ERROR_STOP=1' in psql[-1]['argv'] and '--single-transaction' in psql[-1]['argv'], calls
    assert not any(env.ctr.rglob('_pg_roles*')), list(env.ctr.rglob('*'))     # container copy removed


def test_restore_failure_fails_the_task(env, tmp_path):
    dest = tmp_path / 'pg_roles_postgres_2026-12-23.sql.gz'
    assert dump(env, dest)[0] == 0
    rc, out = env.run([include('tasks/db/db_restore_pg_roles.yaml', _db_container='postgres',
                               _db_username='postgres', _db_source_file=str(dest))],
                      env={'RESTORE_FAIL': '1'})
    assert rc != 0 and "Restore of PostgreSQL roles into 'postgres' failed" in out, out

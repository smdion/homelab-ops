"""tasks/db/db_restore.yaml on a real, throw-away PostgreSQL server: the database holds the backup and nothing else.

Skipped where the server programs are missing (PG_BIN, PATH or /usr/lib/postgresql/*/bin; GitHub's runners have them).
`docker exec <container> <command>` runs the command here, against the test's own server on a socket in a scratch folder.
"""
import gzip
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from test_backup_restore_tasks import Env, PLAYBOOK_BIN, include

FOUND = [Path(p) for p in (os.environ.get('PG_BIN'), str(Path(shutil.which('initdb') or '/none/initdb').parent)) if p]
FOUND += sorted(Path('/usr/lib/postgresql').glob('*/bin'), reverse=True)
PG = next((p for p in FOUND if all((p / tool).exists() for tool in ('initdb', 'pg_ctl', 'psql', 'pg_dump'))), None)
pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN or not PG or os.geteuid() == 0,
                                reason='needs ansible-playbook and the PostgreSQL server programs, not as root')

DOCKER = '''#!%s
import os, shutil, sys
argv = sys.argv[1:]
if argv[0] == 'cp':
    shutil.copy(argv[1], argv[2].split(':', 1)[1])
    sys.exit()
i = 1
while argv[i].startswith('-'):
    i += 2
cmd = argv[i + 1:]
if cmd[0] != 'chown':
    os.execvp(cmd[0], cmd)
'''


@pytest.fixture
def server(tmp_path):
    env = Env(tmp_path)
    home = Path(tempfile.mkdtemp(prefix='pg', dir='/tmp'))        # a socket path has to be short
    (env.bin / 'docker').write_text(DOCKER % sys.executable)
    env.env.update(PATH='%s:%s:%s' % (env.bin, PG, os.environ['PATH']), PGHOST=str(home))
    try:
        subprocess.run([PG / 'initdb', '-D', home / 'data', '-U', 'postgres', '-A', 'trust', '-E', 'UTF8', '--no-sync'],
                       check=True, capture_output=True, timeout=60)
        subprocess.run([PG / 'pg_ctl', '-D', home / 'data', '-w', '-l', home / 'log', '-o',
                        "-c listen_addresses='' -c fsync=off -k %s" % home, 'start'],
                       check=True, stdout=subprocess.DEVNULL, timeout=60)
        yield env
    finally:
        subprocess.run([PG / 'pg_ctl', '-D', home / 'data', '-m', 'immediate', 'stop'], check=False,
                       capture_output=True, timeout=60)
        shutil.rmtree(home, ignore_errors=True)


def sql(env, statement, db='app'):
    return subprocess.run([PG / 'psql', '-U', 'postgres', '-v', 'ON_ERROR_STOP=1', '-qtAc', statement, db], check=True,
                          env=env.env, capture_output=True, text=True, timeout=60).stdout.strip()


def restore(env, tmp_path, text):
    source = tmp_path / 'app.sql.gz'
    source.write_bytes(gzip.compress(text.encode()))
    return env.run([include('tasks/db/db_restore.yaml', _db_name='app', _db_container='postgres',
                            _db_username='postgres', _db_source_file=str(source), _db_is_postgres=True,
                            _db_is_mariadb=False)])


def dump(env):
    return subprocess.run([PG / 'pg_dump', 'app', '--clean', '--if-exists', '--username=postgres'], check=True,
                          env=env.env, capture_output=True, text=True, timeout=60).stdout


def body(text):
    """A dump without the key that newer versions make up for each run."""
    return [line for line in text.splitlines() if not line.startswith(('\\restrict', '\\unrestrict'))]


def test_the_database_holds_the_backup_and_nothing_else(server, tmp_path):
    sql(server, 'CREATE ROLE owner_of_app LOGIN', 'postgres')
    sql(server, 'CREATE DATABASE app OWNER owner_of_app', 'postgres')
    sql(server, 'ALTER DATABASE app SET jit = off', 'postgres')
    sql(server, 'CREATE SCHEMA drizzle; CREATE TABLE drizzle.steps (id int); CREATE TABLE users (id int PRIMARY KEY);'
                'INSERT INTO users VALUES (1); CREATE VIEW names AS SELECT id FROM users;'
                'ALTER TABLE users OWNER TO owner_of_app')
    backup = dump(server)
    # What a newer version of the app did after the backup
    newer = ('CREATE TABLE left_over (id int REFERENCES users); CREATE SCHEMA newer; CREATE TABLE newer.t (id int);'
             "CREATE TYPE mood AS ENUM ('ok'); CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1';"
             'INSERT INTO users VALUES (2)')
    sql(server, newer)
    changed = dump(server)

    # A load that fails half way leaves the database as it was; so does a dump that was cut off
    rc, out = restore(server, tmp_path, backup.replace('-- PostgreSQL database dump complete',
                                                       'SELECT * FROM missing;\n-- PostgreSQL database dump complete'))
    assert rc != 0 and 'the transaction was rolled back' in out, out
    assert body(dump(server)) == body(changed)
    rc, out = restore(server, tmp_path, backup.split('-- PostgreSQL database dump complete')[0])
    assert rc != 0 and 'The dump is cut off' in out, out
    assert body(dump(server)) == body(changed)

    rc, out = restore(server, tmp_path, backup)
    assert rc == 0, out
    assert body(dump(server)) == body(backup)
    assert sql(server, 'SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database()') == 'owner_of_app'
    assert sql(server, 'SHOW jit') == 'off'
    # The app's own user can still use and create in the public schema
    assert sql(server, 'SET ROLE owner_of_app; CREATE TABLE mine (id int); SELECT count(*) FROM users') == '1'


def test_a_database_that_is_not_there_is_made(server, tmp_path):
    rc, out = restore(server, tmp_path, 'CREATE TABLE public.t (id int);\n-- PostgreSQL database dump complete\n')
    assert rc == 0, out
    assert sql(server, 'SELECT count(*) FROM t') == '0'

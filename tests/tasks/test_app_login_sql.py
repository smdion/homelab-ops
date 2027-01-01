"""files/postgres/app_login.sql, run on a real PostgreSQL that lives for this test only (skipped where none is installed).

One object of every kind is made by the superuser and has to belong to the login afterwards, except what an extension owns.
"""
import glob
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SQL = (ROOT / 'files/postgres/app_login.sql').read_text()
HELPER = (ROOT / 'files/postgres/helper_login.sql').read_text()
BIN = os.environ.get('TEST_PG_BIN') or next(
    (str(Path(p).parent) for p in sorted(glob.glob('/usr/lib/postgresql/*/bin/initdb'), reverse=True)), '')
pytestmark = pytest.mark.skipif(not BIN or os.geteuid() == 0, reason='no PostgreSQL server here, or running as root')

OBJECTS = """
CREATE SCHEMA tmpl;
CREATE TABLE t (id serial PRIMARY KEY, n text);
CREATE TABLE g (id int GENERATED ALWAYS AS IDENTITY);
CREATE TABLE p (a int) PARTITION BY RANGE (a);
CREATE TABLE p1 PARTITION OF p FOR VALUES FROM (0) TO (9);
CREATE SEQUENCE lonely;
CREATE VIEW v AS SELECT * FROM t;
CREATE MATERIALIZED VIEW m AS SELECT * FROM t;
CREATE TYPE mood AS ENUM ('a');
CREATE DOMAIN d AS int;
CREATE TYPE comp AS (x int);
CREATE TYPE r AS RANGE (SUBTYPE = int);
CREATE FUNCTION f(int) RETURNS int LANGUAGE sql AS 'SELECT 1';
CREATE PROCEDURE pr() LANGUAGE sql AS 'SELECT 1';
CREATE AGGREGATE agg(int) (SFUNC = int4pl, STYPE = int);
CREATE TABLE tmpl."Odd Name" (id bigserial);
INSERT INTO t (n) VALUES ('x');
"""
USED_BY_THE_APP = """
INSERT INTO t (n) VALUES ('y');
DROP VIEW v;
ALTER TABLE t ADD z int;
ALTER TABLE tmpl."Odd Name" ADD q int;
ALTER TYPE mood ADD VALUE 'b';
REFRESH MATERIALIZED VIEW m;
DROP AGGREGATE agg(int);
DROP TYPE comp;
DROP DOMAIN d;
CREATE TABLE fresh (i int);
CREATE SCHEMA mine;
SELECT count(*) FROM t;
"""


class Server:
    def __init__(self, folder):
        self.folder = folder

    def psql(self, user, password, database, sql, *options):
        done = subprocess.run([BIN + '/psql', '-X', '-q', '-tA', '-v', 'ON_ERROR_STOP=1', '-h', self.folder, '-p', '5499',
                               '-U', user, *options, '-f', '-', database], input=sql, text=True, capture_output=True,
                              env={**os.environ, 'PGPASSWORD': password}, check=False)
        return done.returncode, done.stdout.strip(), done.stderr

    def admin(self, sql, database='app'):
        rc, out, err = self.psql('postgres', 'super', database, sql)
        assert rc == 0, err
        return out

    def give(self, password, parameters='', readers='', database='app', login='app_login'):
        rc, out, err = self.psql('postgres', 'super', database, "\\set password '%s'\n%s" % (password, SQL),
                                 '--single-transaction', '-v', 'login=' + login, '-v', 'database=' + database,
                                 '-v', 'parameters=' + parameters, '-v', 'readers=' + readers)
        assert rc == 0, err
        return out

    def help(self, password, owner):
        rc, _, err = self.psql('postgres', 'super', 'postgres', "\\set password '%s'\n%s" % (password, HELPER),
                               '--single-transaction', '-v', 'login=helper', '-v', 'owner=' + owner, '-v', 'parameters=')
        assert rc == 0, err


@pytest.fixture
def server():
    folder = tempfile.mkdtemp(prefix='pg')          # short: a socket path has a limit of about 100 characters
    (Path(folder) / 'pw').write_text('super\n')
    data, log = folder + '/data', folder + '/log'
    try:
        subprocess.run([BIN + '/initdb', '-D', data, '-U', 'postgres', '-A', 'scram-sha-256', '--pwfile', folder + '/pw'],
                       check=True, capture_output=True)
        subprocess.run([BIN + '/pg_ctl', '-D', data, '-o', "-k %s -h '' -p 5499" % folder, '-l', log, '-w', 'start'],
                       check=True, stdout=subprocess.DEVNULL)
        yield Server(folder)
    finally:
        subprocess.run([BIN + '/pg_ctl', '-D', data, '-m', 'immediate', 'stop'], check=False, capture_output=True)
        shutil.rmtree(folder, ignore_errors=True)


def test_the_login_owns_its_database_and_nothing_else(server):
    server.admin('CREATE DATABASE app;', 'postgres')
    server.admin('CREATE DATABASE other;', 'postgres')
    server.admin('CREATE TABLE secret (s int);', 'other')
    server.admin(OBJECTS)
    has_trgm = server.admin("SELECT count(*) FROM pg_available_extensions WHERE name = 'pg_trgm';") == '1'
    if has_trgm:
        server.admin('CREATE EXTENSION pg_trgm;')

    assert server.give('first') != 'handed over: 0'
    assert server.give('first') == 'handed over: 0'               # again: nothing left to do

    rc, out, err = server.psql('app_login', 'first', 'app', USED_BY_THE_APP)
    assert rc == 0 and out == '2', err
    if has_trgm:                                                  # an app asks for its extension at every start
        assert server.psql('app_login', 'first', 'app', 'CREATE EXTENSION IF NOT EXISTS pg_trgm;')[0] == 0

    assert 'permission denied' in server.psql('app_login', 'first', 'other', 'SELECT * FROM secret;')[2]
    assert 'permission denied' in server.psql('app_login', 'first', 'app', 'CREATE ROLE x;')[2]
    server.admin('CREATE ROLE neighbour LOGIN PASSWORD \'n\';')
    assert 'permission denied for database' in server.psql('neighbour', 'n', 'app', 'SELECT 1;')[2]


def test_a_setting_of_the_superuser_only_when_the_app_names_it(server):
    server.admin('CREATE DATABASE app;', 'postgres')
    restore = "SET session_replication_role = 'replica';"        # how an app loads its own backup without its triggers
    server.give('first')
    assert 'permission denied to set parameter' in server.psql('app_login', 'first', 'app', restore)[2]
    for _ in range(2):
        server.give('first', 'session_replication_role,log_statement')
        assert server.psql('app_login', 'first', 'app', restore + "SET log_statement = 'all';")[0] == 0


def test_the_password_of_the_vault_wins(server):
    server.admin('CREATE DATABASE app;', 'postgres')
    server.give('first')
    server.give('second')
    assert server.psql('app_login', 'first', 'app', 'SELECT 1;')[0] != 0
    assert server.psql('app_login', 'second', 'app', 'SELECT 1;')[0] == 0


def test_a_reader_reads_everything_and_writes_nothing(server):
    server.admin('CREATE DATABASE app;', 'postgres')
    server.admin(OBJECTS)
    for _ in range(2):
        server.give('first', readers='helper')                    # before the reader has a password, and again
    assert server.psql('helper', '', 'app', 'SELECT 1;')[0] != 0
    server.admin('CREATE DATABASE copy;', 'postgres')
    server.give('dev', database='copy', login='dev_login')
    server.help('h', 'dev_login')
    # what the app makes later is covered too
    later = 'CREATE TABLE later (id serial, n int); CREATE SCHEMA new; CREATE TABLE new.x (i serial);'
    assert server.psql('app_login', 'first', 'app', later)[0] == 0
    read = 'SELECT count(*) FROM t; SELECT * FROM later; SELECT * FROM new.x; SELECT last_value FROM lonely; SELECT * FROM v;'
    rc, _, err = server.psql('helper', 'h', 'app', read)
    assert rc == 0, err
    for write in ("INSERT INTO t (n) VALUES ('z');", 'DROP TABLE t;', 'CREATE TABLE mine (i int);', "SELECT nextval('lonely');",
                  'TRUNCATE later;'):
        assert server.psql('helper', 'h', 'app', write)[0] != 0, write


def test_a_helper_makes_the_database_of_its_app_anew_and_no_other(server):
    for database, login in (('app', 'app_login'), ('copy', 'dev_login')):
        server.admin(f'CREATE DATABASE {database};', 'postgres')
        server.give('pw', database=database, login=login)
    server.help('h', 'dev_login')
    assert server.psql('helper', 'h', 'postgres', 'DROP DATABASE copy;')[0] == 0
    assert server.psql('helper', 'h', 'postgres', 'CREATE DATABASE copy OWNER dev_login;')[0] == 0
    assert server.psql('helper', 'h', 'copy', 'SET ROLE dev_login; CREATE TABLE t (i int);')[0] == 0
    assert server.psql('dev_login', 'pw', 'copy', 'DROP TABLE t;')[0] == 0
    for refused in ('DROP DATABASE app;', 'CREATE ROLE x;', 'ALTER ROLE app_login PASSWORD NULL;', 'SET ROLE app_login;'):
        assert server.psql('helper', 'h', 'postgres', refused)[0] != 0, refused
    assert 'permission denied for database' in server.psql('helper', 'h', 'app', 'SELECT 1;')[2]

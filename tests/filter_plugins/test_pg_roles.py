"""filter_plugins/pg_roles.py: role rows to the idempotent roles SQL of tasks/db/db_dump_pg_roles.yaml.

The superuser is skipped (its password is the container POSTGRES_PASSWORD), every other role is created only when
missing and never altered, memberships are granted, and quoting can not break out of identifiers or literals.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'filter_plugins'))
import pg_roles  # noqa: E402

FAKE_HASH = 'SCRAM-SHA-256$4096:c2FsdA==$c3RvcmVk:c2VydmVy'   # shape only, not a real credential


def row(name, **kw):
    base = {'rolname': name, 'rolsuper': False, 'rolinherit': True, 'rolcreaterole': False, 'rolcreatedb': False,
            'rolcanlogin': True, 'rolreplication': False, 'rolbypassrls': False, 'rolconnlimit': -1,
            'rolvaliduntil': None, 'rolpassword': FAKE_HASH, 'member_of': []}
    base.update(kw)
    return base


LIVE_SHAPE = [row('postgres', rolsuper=True, rolcreaterole=True, rolcreatedb=True, rolreplication=True,
                  rolbypassrls=True), row('zipline')]


def test_superuser_is_skipped_and_app_role_created_if_missing():
    sql = pg_roles.pg_roles_sql(LIVE_SHAPE, ['postgres'])
    body = [x for x in sql.splitlines() if not x.startswith('--')]
    assert not any('postgres' in x for x in body)          # no CREATE, no GRANT, no hash of the superuser
    assert sql.count('CREATE ROLE') == 1
    line = [x for x in sql.splitlines() if 'CREATE ROLE "zipline"' in x][0]
    assert line.startswith("DO $pgroles$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'zipline')")
    assert ('WITH NOSUPERUSER INHERIT NOCREATEROLE NOCREATEDB LOGIN NOREPLICATION NOBYPASSRLS CONNECTION LIMIT -1 '
            "PASSWORD '%s'" % FAKE_HASH) in line
    assert line.endswith('END IF; END $pgroles$;')


def test_existing_roles_are_never_altered():
    # idempotent + safe on a live server: no ALTER ROLE, no DROP, so a rotated live password is kept
    sql = pg_roles.pg_roles_sql(LIVE_SHAPE + [row('app2', rolcanlogin=False, rolpassword=None)], ['postgres'])
    assert 'ALTER ROLE' not in sql and 'DROP' not in sql
    assert sql.count('IF NOT EXISTS') == 2
    app2 = [x for x in sql.splitlines() if '"app2"' in x][0]
    assert 'NOLOGIN' in app2 and 'PASSWORD' not in app2


def test_input_as_json_text_and_names():
    text = json.dumps(LIVE_SHAPE)
    assert pg_roles.pg_roles_sql(text, ['postgres']) == pg_roles.pg_roles_sql(LIVE_SHAPE, ['postgres'])
    assert pg_roles.pg_roles_names(text, ['postgres']) == ['zipline']
    assert pg_roles.pg_roles_names('[]', ['postgres']) == []


def test_only_superuser_gives_a_valid_file_without_roles():
    # the immich server today: only postgres, so the file is the header and SET, no CREATE ROLE
    sql = pg_roles.pg_roles_sql([LIVE_SHAPE[0]], ['postgres'])
    assert 'CREATE ROLE' not in sql and 'SET client_min_messages' in sql


def test_builtin_roles_are_never_written():
    sql = pg_roles.pg_roles_sql([row('pg_monitor'), row('zipline')], ['postgres'])
    assert 'pg_monitor' not in sql and sql.count('CREATE ROLE') == 1


def test_memberships_are_granted():
    rows = [row('readers', rolcanlogin=False, rolpassword=None), row('zipline', member_of=['readers', 'pg_read_all_data'])]
    sql = pg_roles.pg_roles_sql(rows, ['postgres'])
    assert 'GRANT "readers" TO "zipline";' in sql and 'GRANT "pg_read_all_data" TO "zipline";' in sql
    # grants come after every CREATE, so a group created later in the file already exists
    assert sql.index('GRANT') > sql.rindex('CREATE ROLE')


def test_quoting_can_not_break_out():
    sql = pg_roles.pg_roles_sql([row('we"ird', rolpassword="pa'ss")], [])
    assert 'CREATE ROLE "we""ird"' in sql and "rolname = 'we\"ird'" in sql and "PASSWORD 'pa''ss'" in sql


def test_dollar_tag_in_a_value_is_refused():
    with pytest.raises(ValueError):
        pg_roles.pg_roles_sql([row('x', rolpassword='a$pgroles$b')], [])


def test_valid_until_and_connlimit():
    sql = pg_roles.pg_roles_sql([row('tmp', rolconnlimit=5, rolvaliduntil='2027-01-01T00:00:00+00:00')], [])
    assert 'CONNECTION LIMIT 5' in sql and "VALID UNTIL '2027-01-01T00:00:00+00:00'" in sql


def test_query_reads_pg_authid_without_builtin_roles():
    q = pg_roles.pg_roles_query()
    assert 'FROM pg_authid' in q and "!~ '^pg_'" in q and 'json_agg' in q and 'member_of' in q

"""tasks/restore/discover_archives.yaml (plan PR 2: remediation #1 + #36, LR-S19), run for real with ansible-playbook
against fake archive directories (the harness of test_backup_restore_tasks.py: localhost, no real host or vault).

Covers: the newest archive per stack and per database, "stacks n/n" / "DBs n/n", a clear failure for any missing
archive, allow_missing, restore_date, and the database scope read from container_definitions (#1).
"""
import json
import os
import re
import time

import pytest

from test_backup_restore_tasks import Env, PLAYBOOK_BIN  # noqa: F401  (PLAYBOOK_BIN drives the skip marker there)

pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

DAY = 86400


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def touch(path, age_days):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('x')
    t = time.time() - age_days * DAY
    os.utime(path, (t, t))
    return path


def discover(env, base, **include_vars):
    tasks = [
        {'name': 'discover', 'ansible.builtin.include_tasks': 'tasks/restore/discover_archives.yaml',
         'vars': include_vars},
        {'name': 'show', 'ansible.builtin.debug': {
            'msg': 'RESULT {{ {"files": _archive_files | map("basename") | list,'
                   ' "stacks": _da_stack_map | dict2items | map(attribute="key") | list,'
                   ' "dbs": _da_db_map | dict2items | map(attribute="key") | list,'
                   ' "db_files": _da_db_map.values() | map("basename") | list,'
                   ' "scope": _da_db_scope | map(attribute="container") | list,'
                   ' "summary": _da_summary} | to_json }}'}},
    ]
    return env.run(tasks, play_vars={'backup_base_dir': str(base)},
                   vars_files=['vars/definitions/app_definitions.yaml'])


def result(out):
    """The RESULT dict the 'show' task printed (the debug output escapes its quotes)."""
    m = re.search(r'"msg": "(RESULT .*)"\s*$', out, re.M)
    assert m, out
    return json.loads(json.loads('"%s"' % m.group(1))[len('RESULT '):])


def stacks_base(tmp_path):
    base = tmp_path / 'backup'
    touch(base / 'auth' / 'backup_auth_appdata_2026-12-01.tar.gz', 21)
    touch(base / 'auth' / 'backup_auth_appdata_2026-12-08.tar.gz', 14)    # newest auth
    touch(base / 'media' / 'backup_media_appdata_2026-12-08.tar.gz', 14)
    touch(base / 'media' / 'backup_media_appdata_2026-12-15.tar.gz', 7)   # newest media
    return base


def test_all_stacks_present_picks_newest(env, tmp_path):
    rc, out = discover(env, stacks_base(tmp_path), discover_stacks=['auth', 'media'])
    assert rc == 0, out
    assert 'backup_auth_appdata_2026-12-08.tar.gz' in out and 'backup_media_appdata_2026-12-15.tar.gz' in out, out
    r = result(out)
    assert r['summary'] == 'stacks 2/2, DBs 0/0', r
    assert r['files'] == ['backup_auth_appdata_2026-12-08.tar.gz', 'backup_media_appdata_2026-12-15.tar.gz'], r


def test_missing_stack_fails_clearly(env, tmp_path):
    # LR-S19: dr_rebuild used to skip a stack without an archive (and only failed when none at all was found)
    rc, out = discover(env, stacks_base(tmp_path), discover_stacks=['auth', 'vpn', 'media'])
    assert rc != 0, out
    assert 'No backup archive for stack vpn' in out, out
    assert 'stacks 2/3' in out, out
    assert '-e allow_missing=vpn' in out, out


def test_allow_missing_goes_on_without_the_named_stack(env, tmp_path):
    rc, out = discover(env, stacks_base(tmp_path), discover_stacks=['auth', 'vpn', 'media'], allow_missing='vpn')
    assert rc == 0, out
    r = result(out)
    assert r['summary'] == 'stacks 2/3 (allowed missing: vpn), DBs 0/0', r
    assert r['stacks'] == ['auth', 'media'], r


def test_allow_missing_does_not_cover_other_names(env, tmp_path):
    rc, out = discover(env, stacks_base(tmp_path), discover_stacks=['auth', 'vpn', 'dev'], allow_missing='vpn')
    assert rc != 0, out
    assert 'No backup archive for stack dev' in out, out


def test_restore_date_picks_that_day(env, tmp_path):
    rc, out = discover(env, stacks_base(tmp_path), discover_stacks=['auth'], restore_date='2026-12-01')
    assert rc == 0, out
    r = result(out)
    assert r['files'] == ['backup_auth_appdata_2026-12-01.tar.gz'], r
    assert r['summary'] == 'stacks 1/1, DBs 0/0 (date 2026-12-01)', r


def db_base(tmp_path):
    base = tmp_path / 'backup'
    dbs = base / 'databases'
    touch(dbs / 'backup_authentik_2026-12-07.sql.gz', 15)
    touch(dbs / 'backup_authentik_2026-12-14.sql.gz', 8)   # newest authentik
    touch(dbs / 'backup_semaphore_2026-12-14.sql', 8)      # plain .sql is accepted by default
    return base


def test_db_dumps_present(env, tmp_path):
    rc, out = discover(env, db_base(tmp_path), discover_db_names=['authentik', 'semaphore'])
    assert rc == 0, out
    r = result(out)
    assert r['summary'] == 'stacks 0/0, DBs 2/2', r
    assert sorted(r['db_files']) == ['backup_authentik_2026-12-14.sql.gz', 'backup_semaphore_2026-12-14.sql'], r


def test_missing_db_dump_fails_clearly(env, tmp_path):
    rc, out = discover(env, db_base(tmp_path), discover_db_names=['authentik', 'mealie'])
    assert rc != 0, out
    assert 'No backup archive for database mealie' in out, out
    assert 'DBs 1/2' in out, out


def test_missing_db_dump_allowed(env, tmp_path):
    rc, out = discover(env, db_base(tmp_path), discover_db_names=['authentik', 'mealie'], allow_missing='mealie')
    assert rc == 0, out
    r = result(out)
    assert r['dbs'] == ['authentik'] and r['summary'] == 'stacks 0/0, DBs 1/2 (allowed missing: mealie)', r


def test_db_exts_restrict_the_match(env, tmp_path):
    # restore_app only takes .sql.gz: the plain .sql semaphore dump does not count there
    rc, out = discover(env, db_base(tmp_path), discover_db_names=['semaphore'], discover_db_exts=['sql.gz'])
    assert rc != 0, out
    assert 'No backup archive for database semaphore' in out, out


def test_skip_dbs_leaves_a_name_out(env, tmp_path):
    rc, out = discover(env, db_base(tmp_path), discover_db_names=['authentik', 'mealie'], skip_dbs='mealie')
    assert rc == 0, out
    assert result(out)['summary'] == 'stacks 0/0, DBs 1/1', out


CONTAINERS = {'postgres': {'stack': 'databases'}, 'mariadb': {'stack': 'databases'}}
CONFIGS = ['vars/configs/db_primary_postgres.yaml', 'vars/configs/db_primary_mariadb.yaml',
           'vars/configs/db_secondary_postgres.yaml']


def test_db_scope_follows_container_definitions(env, tmp_path):
    # Remediation #1: the scope used to come from `container_name:` lines in stacks/<s>/docker-compose.yaml, which
    # are generation stubs, so no database was ever in scope. Now: container_definitions[<db container>].stack.
    base = tmp_path / 'backup'
    (base / 'databases').mkdir(parents=True)
    touch(base / 'databases' / 'backup_databases_appdata_2026-12-14.tar.gz', 1)
    tasks_vars = {'discover_stacks': [], 'discover_db_configs': CONFIGS, 'allow_missing': 'x'}
    # databases is restored: postgres + mariadb in scope (postgres-immich is not a catalog container yet)
    rc, out = env.run(
        [{'name': 'discover', 'ansible.builtin.include_tasks': 'tasks/restore/discover_archives.yaml',
          'vars': dict(tasks_vars, discover_stacks=['databases'])},
         {'name': 'show', 'ansible.builtin.debug': {'msg': 'SCOPE {{ _da_db_scope | map(attribute="container") | list }}'}}],
        play_vars={'backup_base_dir': str(base), 'container_definitions': CONTAINERS},
        vars_files=['vars/definitions/app_definitions.yaml'])
    # every in-scope DB has no dump here, so the run fails: proof that the databases were in scope at all
    assert rc != 0, out
    assert 'No backup archive for database ' in out, out
    m = re.search(r'stacks 1/1, DBs 0/(\d+)', out)
    assert m and int(m.group(1)) > 0, out
    # stacks without the DB containers (the dev role): nothing in scope, nothing to find, success
    rc, out = env.run(
        [{'name': 'discover', 'ansible.builtin.include_tasks': 'tasks/restore/discover_archives.yaml',
          'vars': dict(tasks_vars, discover_stacks=['infra', 'dev'], allow_missing='infra,dev')},
         {'name': 'show', 'ansible.builtin.debug': {'msg': 'SCOPE {{ _da_db_scope | length }} {{ _da_summary }}'}}],
        play_vars={'backup_base_dir': str(base), 'container_definitions': CONTAINERS},
        vars_files=['vars/definitions/app_definitions.yaml'])
    assert rc == 0, out
    assert 'SCOPE 0 stacks 0/2 (allowed missing: infra, dev), DBs 0/0' in out, out


# ── PostgreSQL roles files (tasks/db/db_dump_pg_roles.yaml) ────────────────────────────────────────────────────
# The dumps carry no roles, so a database owned by its own role (zipline) fails on a fresh server without the
# roles file: discovery finds pg_roles_<container>_<date>.sql.gz and fails without it, like any other archive.

def roles_base(tmp_path):
    base = db_base(tmp_path)
    dbs = base / 'databases'
    touch(dbs / 'pg_roles_postgres_2026-12-07.sql.gz', 15)
    touch(dbs / 'pg_roles_postgres_2026-12-14.sql.gz', 8)          # newest
    touch(dbs / 'pg_roles_postgres-immich_2026-12-14.sql.gz', 8)  # another server: never picked for postgres
    return base


def roles_discover(env, base, **include_vars):
    tasks = [
        {'name': 'discover', 'ansible.builtin.include_tasks': 'tasks/restore/discover_archives.yaml',
         'vars': include_vars},
        {'name': 'show', 'ansible.builtin.debug': {
            'msg': 'RESULT {{ {"roles": _da_pg_roles_map | dict2items | map(attribute="key") | list,'
                   ' "roles_files": _da_pg_roles_map.values() | map("basename") | list,'
                   ' "summary": _da_summary} | to_json }}'}},
    ]
    return env.run(tasks, play_vars={'backup_base_dir': str(base)},
                   vars_files=['vars/definitions/app_definitions.yaml'])


def test_roles_file_present_picks_newest_of_that_server(env, tmp_path):
    rc, out = roles_discover(env, roles_base(tmp_path), discover_db_names=['authentik'],
                             discover_pg_roles_containers=['postgres'])
    assert rc == 0, out
    r = result(out)
    assert r['roles'] == ['postgres'] and r['roles_files'] == ['pg_roles_postgres_2026-12-14.sql.gz'], r
    assert r['summary'] == 'stacks 0/0, DBs 1/1, roles 1/1', r


def test_roles_list_given_as_text(env, tmp_path):
    # restore_app / test_backup_restore build the list with a multi-line template, which can arrive as text
    rc, out = roles_discover(env, roles_base(tmp_path), discover_pg_roles_containers="['postgres-immich']")
    assert rc == 0, out
    assert result(out)['roles_files'] == ['pg_roles_postgres-immich_2026-12-14.sql.gz'], out


def test_missing_roles_file_fails_clearly(env, tmp_path):
    rc, out = roles_discover(env, db_base(tmp_path), discover_db_names=['authentik'],
                             discover_pg_roles_containers=['postgres'])
    assert rc != 0, out
    assert 'No backup archive for roles file pg_roles_postgres' in out, out
    assert 'roles 0/1' in out and 'zipline' in out, out          # the message says why it matters
    assert 'allow_missing=pg_roles_postgres' in out, out


def test_missing_roles_file_allowed(env, tmp_path):
    rc, out = roles_discover(env, db_base(tmp_path), discover_db_names=['authentik'],
                             discover_pg_roles_containers=['postgres'], allow_missing='pg_roles_postgres')
    assert rc == 0, out
    r = result(out)
    assert r['roles'] == [] and r['summary'] == 'stacks 0/0, DBs 1/1, roles 0/1 (allowed missing: pg_roles_postgres)', r


def test_no_roles_asked_keeps_the_summary(env, tmp_path):
    # MariaDB-only and stack-only callers (dr_rebuild) ask for no roles: the summary is unchanged
    rc, out = roles_discover(env, roles_base(tmp_path), discover_db_names=['authentik'])
    assert rc == 0, out
    assert result(out)['summary'] == 'stacks 0/0, DBs 1/1', out


def test_db_scope_adds_the_postgres_roles_file(env, tmp_path):
    # The restore test passes discover_db_configs: the in-scope PostgreSQL server needs its roles file, MariaDB none
    base = tmp_path / 'backup'
    touch(base / 'databases' / 'backup_databases_appdata_2026-12-14.tar.gz', 1)
    rc, out = env.run(
        [{'name': 'discover', 'ansible.builtin.include_tasks': 'tasks/restore/discover_archives.yaml',
          'vars': {'discover_stacks': ['databases'], 'discover_db_configs': CONFIGS}}],
        play_vars={'backup_base_dir': str(base), 'container_definitions': CONTAINERS},
        vars_files=['vars/definitions/app_definitions.yaml'])
    assert rc != 0, out
    assert 'roles file pg_roles_postgres' in out and 'pg_roles_mariadb' not in out, out
    assert 'roles 0/1' in out, out

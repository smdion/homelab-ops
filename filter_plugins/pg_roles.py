"""PostgreSQL roles backup: role rows (pg_authid + memberships, as JSON) to idempotent, restore-ready SQL.

Why (DR gap found by `Test — Restore [Core]`, task 31548, 2026-12-22): the per-database `pg_dump` files carry no
roles, so a dump that says `OWNER TO zipline` fails under ON_ERROR_STOP on a fresh server where that role does not
exist. tasks/db/db_dump_pg_roles.yaml queries the roles of a server (the JSON shape is in ROLE_QUERY) and writes the
SQL this filter returns as pg_roles_<container>_<date>.sql.gz next to the database dumps; the restore paths apply it
(tasks/db/db_restore_pg_roles.yaml) before restoring any database of that server.

The generated SQL is idempotent and safe to run against a live server:
  * every role is created only if it does not exist (a DO block), with the attributes and password hash it had when
    the backup was taken;
  * an existing role is never altered, so a restore can not roll a live password (rotated after the backup) back;
  * the roles in `skip` are left out entirely: the bootstrap superuser (`postgres`) is created by the container image
    from POSTGRES_PASSWORD (the vault), and restoring its old hash would override that;
  * built-in roles (pg_*) are never in the input (ROLE_QUERY filters them);
  * memberships are re-granted with GRANT, which PostgreSQL only answers with a NOTICE when it already holds.
"""

DOLLAR_TAG = '$pgroles$'

# Run as the superuser: pg_authid (unlike pg_roles) exposes rolpassword. One JSON array, one object per role.
ROLE_QUERY = (
    "SELECT coalesce(json_agg(r ORDER BY r.rolname), '[]') FROM ("
    "SELECT a.rolname, a.rolsuper, a.rolinherit, a.rolcreaterole, a.rolcreatedb, a.rolcanlogin, "
    "a.rolreplication, a.rolbypassrls, a.rolconnlimit, a.rolvaliduntil, a.rolpassword, "
    "coalesce((SELECT json_agg(g.rolname ORDER BY g.rolname) FROM pg_auth_members m "
    "JOIN pg_roles g ON g.oid = m.roleid WHERE m.member = a.oid), '[]') AS member_of "
    "FROM pg_authid a WHERE a.rolname !~ '^pg_') r"
)

_FLAGS = [
    ('rolsuper', 'SUPERUSER', 'NOSUPERUSER'),
    ('rolinherit', 'INHERIT', 'NOINHERIT'),
    ('rolcreaterole', 'CREATEROLE', 'NOCREATEROLE'),
    ('rolcreatedb', 'CREATEDB', 'NOCREATEDB'),
    ('rolcanlogin', 'LOGIN', 'NOLOGIN'),
    ('rolreplication', 'REPLICATION', 'NOREPLICATION'),
    ('rolbypassrls', 'BYPASSRLS', 'NOBYPASSRLS'),
]


def _ident(name):
    return '"' + str(name).replace('"', '""') + '"'


def _literal(value):
    text = str(value)
    if DOLLAR_TAG in text:
        raise ValueError('pg_roles_sql: a value contains the dollar-quote tag %s' % DOLLAR_TAG)
    return "'" + text.replace("'", "''") + "'"


def _parse(rows):
    if isinstance(rows, str):
        import json
        rows = json.loads(rows or '[]')
    return list(rows or [])


def pg_roles_sql(rows, skip=('postgres',)):
    """Idempotent SQL that recreates the roles in ``rows`` (the ROLE_QUERY result) except those in ``skip``."""
    skip_set = {str(s) for s in (skip if isinstance(skip, (list, tuple, set)) else [skip])}
    roles = sorted((r for r in _parse(rows) if str(r['rolname']) not in skip_set and not
                    str(r['rolname']).startswith('pg_')), key=lambda r: str(r['rolname']))
    out = ['-- PostgreSQL roles (homelab-ops tasks/db/db_dump_pg_roles.yaml): created only when missing,',
           '-- existing roles are left as they are. Skipped: %s.' % (', '.join(sorted(skip_set)) or 'none'),
           'SET client_min_messages = warning;']
    for r in roles:
        name = str(r['rolname'])
        attrs = [on if r.get(key) else off for key, on, off in _FLAGS]
        attrs.append('CONNECTION LIMIT %d' % int(r.get('rolconnlimit', -1) if r.get('rolconnlimit') is not None
                                                 else -1))
        if r.get('rolpassword'):
            attrs.append('PASSWORD ' + _literal(r['rolpassword']))
        if r.get('rolvaliduntil'):
            attrs.append('VALID UNTIL ' + _literal(r['rolvaliduntil']))
        out.append('DO %s BEGIN IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s) THEN '
                   'CREATE ROLE %s WITH %s; END IF; END %s;'
                   % (DOLLAR_TAG, _literal(name), _ident(name), ' '.join(attrs), DOLLAR_TAG))
    for r in roles:
        for group in r.get('member_of') or []:
            if str(group).startswith('pg_') or str(group) in skip_set or str(group) in {str(x['rolname']) for x in roles}:
                out.append('GRANT %s TO %s;' % (_ident(group), _ident(r['rolname'])))
    return '\n'.join(out) + '\n'


def pg_roles_names(rows, skip=('postgres',)):
    """The role names pg_roles_sql writes (for the backup log line; never the hashes)."""
    skip_set = {str(s) for s in (skip if isinstance(skip, (list, tuple, set)) else [skip])}
    return sorted(str(r['rolname']) for r in _parse(rows)
                  if str(r['rolname']) not in skip_set and not str(r['rolname']).startswith('pg_'))


def pg_roles_query(_unused=None):
    """ROLE_QUERY, so the dump task and this filter share one definition: ``'' | pg_roles_query``."""
    return ROLE_QUERY


class FilterModule(object):
    def filters(self):
        return {'pg_roles_sql': pg_roles_sql, 'pg_roles_names': pg_roles_names, 'pg_roles_query': pg_roles_query}

"""The database logins of apps (tasks/db/ensure_app_logins.yaml).

An app that signs in to PostgreSQL with a login of its own says so in its entry in vars/definitions/stacks/<stack>.yaml:

    apps:
      example:
        db_config: db_primary_postgres
        db_names: [example]
        db_user: example
        db_password: "{{ <its key in the vault> }}"
        db_parameters: [session_replication_role]   # rare: server settings only a superuser may change, and this app does
        db_readers: [example_scripts]               # rare: other logins that may read all of it
        db_helper:                                  # rare: a login for scripts that drop, create and fill these databases
          user: example_scripts
          password: "{{ <its key in the vault> }}"

The login owns the databases of the app and nothing else. MariaDB logins are not made here: they come back from the accounts
file of the backup (tasks/db/db_restore_accounts.yaml).
"""

import re

NAME = re.compile(r'^[a-z_][a-z0-9_]{0,62}$')
DATABASE = re.compile(r'^[A-Za-z0-9_-]{1,63}$')
SYSTEM = {'postgres', 'public'}


def app_logins(app_definitions, db_servers, stack='', container='', databases=None):
    """[{app, server, user, database, parameters, readers, helper_of}]: one entry for each database of each app with a login of
    its own, and one more for the helper of an app, whose helper_of is the login of that app (empty in all the others).

    stack     -- only the apps of this stack (what a deploy starts)
    container -- only databases of this database container, and databases -- only these (what a restore has loaded)

    The passwords are not in the result: the caller reads db_password, or db_helper.password, of app_definitions[app].
    """
    out = []
    for name, app in sorted((app_definitions or {}).items()):
        if not isinstance(app, dict) or not app.get('db_user') or (stack and app.get('stack') != stack):
            continue
        server = (db_servers or {}).get(app.get('db_config'))
        if not server or not server.get('is_postgres'):
            raise ValueError('app_logins: %s has a db_user, which needs a PostgreSQL server as its db_config' % name)
        if container and server['db_container_name'] != container:
            continue
        if not NAME.match(str(app['db_user'])) or app['db_user'] in SYSTEM:
            raise ValueError('app_logins: %r is no usable db_user for %s' % (app['db_user'], name))
        for key in ('db_parameters', 'db_readers'):
            if not isinstance(app.get(key) or [], list) or not all(NAME.match(str(x)) for x in app.get(key) or []):
                raise ValueError('app_logins: %s of %s has to be a list of names' % (key, name))
        common = {'app': name, 'server': app['db_config'], 'parameters': ','.join(app.get('db_parameters') or [])}
        mine = []
        for database in app.get('db_names') or []:
            if not DATABASE.match(str(database)) or database in SYSTEM:
                raise ValueError('app_logins: %r is no usable database name for %s' % (database, name))
            if databases is None or database in databases:
                mine.append({**common, 'user': app['db_user'], 'database': database,
                             'readers': ','.join(app.get('db_readers') or []), 'helper_of': ''})
        helper = app.get('db_helper')
        if helper and (not NAME.match(str(helper.get('user'))) or helper['user'] in SYSTEM | {app['db_user']}):
            raise ValueError('app_logins: %r is no usable db_helper for %s' % (helper.get('user'), name))
        if helper and mine:      # after the login it is a helper of; the database is only where the SQL runs
            mine.append({**common, 'user': helper['user'], 'database': 'postgres', 'readers': '', 'helper_of': app['db_user']})
        out += mine
    return out


class FilterModule:
    def filters(self):
        return {'app_logins': app_logins}

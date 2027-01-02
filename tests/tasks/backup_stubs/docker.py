"""Stub `docker` for tests/tasks/test_backup_restore_tasks.py (the test prepends a shebang and puts it first on PATH).

Plays the database containers the backup / restore tasks talk to and logs every call (JSON lines in $DOCKER_LOG).
"Container" files live under $FAKE_CTR. Behaviour is chosen by environment variables:
  DUMP_MODE         ok (a realistic dump) | fail (error, exit 1) | empty (no output, exit 0) | tiny (a few bytes)
                    | partial (a realistic start, then an error exit: only pipefail can catch it)
  DUMP_FAIL_DB      database name whose pg_dump / mysqldump fails
  READY_FAIL        container name whose pg_isready / mysqladmin ping fails
  RESTORE_FAIL      1: psql -f / the mysql import reports an SQL error and exits non-zero
  DOCKER_EXEC_FAIL  container name for which every `docker exec` fails
  PG_ROLES_JSON     the JSON the roles query (db_dump_pg_roles.yaml) prints (default [])
  ROLES_FAIL        1: the roles query fails
  APP_STATE         "<status> <health>" of every container (default "running healthy")
  APP_RESTARTS      1: every look finds another start time
  START_FAIL        1: `docker start` fails
  MARIADB_THERE     the accounts and tables db_restore_accounts.yaml finds (default: root only)
  DATABASES_THERE   the databases the server has, separated by spaces (default: all the tests use)
  LIST_FAIL         1: the server cannot list its databases
  TABLE_COUNT       what the table count of a PostgreSQL database prints (default 1); 0 for the database EMPTY_DB
"""

import json
import os
import subprocess
import sys
import time

ctr_root = os.environ.get('FAKE_CTR', '/nonexistent')


def ctr_path(path):
    return os.path.join(ctr_root, path.lstrip('/'))


def log(entry):
    with open(os.environ['DOCKER_LOG'], 'a') as f:
        f.write(json.dumps(entry) + '\n')


def dump(engine, db):
    mode = os.environ.get('DUMP_MODE', 'ok')
    if mode == 'fail' or db == os.environ.get('DUMP_FAIL_DB'):
        sys.stderr.write('%s: error: connection to server failed\n' % engine)
        return 1
    if mode == 'empty':
        return 0
    if mode == 'tiny':
        sys.stdout.write('--\n')
        return 0
    head = '--\n-- PostgreSQL database dump\n--\n' if engine == 'pg_dump' else '-- MariaDB dump 10.19\n'
    sys.stdout.write(head + 'SET statement_timeout = 0;\nSET client_encoding = \'UTF8\';\n'
                     + 'CREATE TABLE %s_t (id integer);\n' % db)
    if mode == 'partial':                    # died half way: plenty of output, then an error exit
        sys.stdout.flush()
        sys.stderr.write('%s: error: query failed: server closed the connection unexpectedly\n' % engine)
        return 1
    sys.stdout.write('-- dump complete\n')
    return 0


def databases():
    if os.environ.get('LIST_FAIL'):
        sys.stderr.write('error: connection to server failed\n')
        return 1
    print('\n'.join(os.environ.get('DATABASES_THERE', 'authentik zipline mealie semaphore filerun ansible_logging').split()))
    return 0


def main(argv):
    if not argv:
        return 0
    if argv[0] == 'cp':
        src, dst = argv[1], argv[2]
        container, path = dst.split(':', 1)
        with open(src, 'rb') as f:
            data = f.read()
        log({'argv': argv, 'container': container, 'src_mode': oct(os.stat(src).st_mode & 0o777)[2:],
             'content_head': data[:200].decode(errors='replace')})
        os.makedirs(os.path.dirname(ctr_path(path)), exist_ok=True)
        with open(ctr_path(path), 'wb') as f:
            f.write(data)
        return 0
    if argv[0] != 'exec':
        log({'argv': argv})
        if argv[0] == 'inspect' and '.State.StartedAt' in ' '.join(argv):     # verify_app_containers.yaml
            print(os.environ.get('APP_STATE', 'running healthy'),
                  time.time() if os.environ.get('APP_RESTARTS') else '2027-01-03T03:00:00Z')
        if argv[0] == 'start' and os.environ.get('START_FAIL'):
            sys.stderr.write('Error response from daemon: port is already allocated\n')
            return 1
        return 0
    # docker exec [-e K=V] [-u U] [-i] <container> <cmd...>
    i = 1
    while argv[i].startswith('-'):
        i += 2 if argv[i] in ('-e', '-u') else 1
    container, cmd = argv[i], argv[i + 1:]
    log({'argv': argv, 'container': container})
    if container == os.environ.get('DOCKER_EXEC_FAIL'):
        sys.stderr.write('Error response from daemon: container %s is not running\n' % container)
        return 1
    prog = cmd[0]
    if prog in ('pg_isready', 'mysqladmin'):
        return 1 if container == os.environ.get('READY_FAIL') else 0
    if prog == 'pg_dump':
        return dump(prog, cmd[1])
    if prog == 'mysqldump':
        return dump(prog, cmd[-1])
    if prog == 'id':
        print(0)
        return 0
    if prog in ('chown', 'chmod'):
        return 0
    if prog == 'rm':
        for path in cmd[1:]:
            if not path.startswith('-') and os.path.exists(ctr_path(path)):
                os.remove(ctr_path(path))
        return 0
    if prog == 'psql':
        if '-f' in cmd and cmd[cmd.index('-f') + 1] == '-':                    # ensure_app_logins.yaml
            log({'argv': ['login'], 'database': cmd[-1], 'sql': sys.stdin.read(),
                 'set': [cmd[n + 1] for n, a in enumerate(cmd) if a == '-v']})
            print('handed over: 3')
            return 0
        if '-f' in cmd:
            if 'ON_ERROR_STOP=1' not in cmd:
                sys.stderr.write('stub: psql -f called without ON_ERROR_STOP=1\n')
                return 2
            if not os.path.exists(ctr_path(cmd[cmd.index('-f') + 1])):
                sys.stderr.write('psql: error: could not open file\n')
                return 1
            if os.environ.get('RESTORE_FAIL'):
                print('SET\nCREATE TABLE')
                sys.stderr.write('psql:/tmp/x.sql:42: ERROR:  relation "missing" does not exist\n')
                return 3
            print('SET\nCREATE TABLE\nALTER TABLE\nCOMMIT')
            return 0
        if '-c' in cmd and 'pg_authid' in cmd[cmd.index('-c') + 1]:     # db_dump_pg_roles.yaml role query
            if os.environ.get('ROLES_FAIL'):
                sys.stderr.write('psql: error: permission denied for table pg_authid\n')
                return 1
            print(os.environ.get('PG_ROLES_JSON', '[]'))
            return 0
        if '-c' in cmd and 'information_schema.tables' in cmd[cmd.index('-c') + 1]:     # db_count.yaml
            print(' %s' % ('0' if cmd[-1] == os.environ.get('EMPTY_DB') else os.environ.get('TABLE_COUNT', '1')))
            return 0
        if '-tAc' in cmd and 'SELECT datname FROM pg_database' in cmd:          # pre_restore_safety_dump.yaml
            return databases()
        if '-tAc' in cmd:
            print('1')
        return 0
    if prog == 'mysql':
        if cmd[-1] == 'SHOW DATABASES':
            return databases()
        if 'information_schema.tables' in cmd[-1] and 'DROP' in cmd[-1]:     # db_restore.yaml empties the database
            print('DROP TABLE IF EXISTS `left_over`;')
        if 'mysql.user' in cmd[-1]:                                            # db_restore_accounts.yaml looks around
            print(os.environ.get('MARIADB_THERE', 'account root@%'))
        if '-i' in argv[:i]:                                                   # and creates what is missing
            log({'argv': ['accounts'], 'sql': sys.stdin.read()})
        return 0
    if prog == 'sh' and cmd[1] == '-c':
        # The script runs here, on the test machine: container paths in its arguments map to $FAKE_CTR, `mysql` is
        # the stub next to this file.
        args = [ctr_path(a) if a.startswith('/tmp/') else a for a in cmd[3:]]
        script = cmd[2]
        if 'mysql -u' in script and 'cat "$1"' in script:          # db_restore.yaml mysql import
            if os.environ.get('RESTORE_FAIL'):
                script = script.replace('| mysql -u', '| MYSQL_IMPORT_FAIL=1 mysql -u')
        return subprocess.call(['sh', '-c', script] + args)
    sys.stderr.write('stub docker: unhandled exec %r\n' % cmd)
    return 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

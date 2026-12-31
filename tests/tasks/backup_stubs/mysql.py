"""Stub `mysql` client for tests/tasks/test_backup_restore_tasks.py: runs inside the stub docker's `sh -c`.

  MYSQL_LIST_FAIL=1         the user list query (FROM mysql.user) fails
  MYSQL_GRANT_FAIL=<user>   SHOW GRANTS for that user fails
  MYSQL_IMPORT_FAIL=1       an import read from stdin reports an SQL error
  MYSQL_IMPORT_COPY=<file>  what an import read from stdin
"""

import os
import sys

USERS = ['semaphore', 'ledgr']


def main(argv):
    if '-e' not in argv:                                  # import from stdin (db_restore.yaml)
        text = sys.stdin.read()
        if os.environ.get('MYSQL_IMPORT_COPY'):
            with open(os.environ['MYSQL_IMPORT_COPY'], 'w') as f:
                f.write(text)
        if os.environ.get('MYSQL_IMPORT_FAIL'):
            sys.stderr.write('ERROR 1146 (42S02) at line 3: relation "missing" does not exist\n')
            return 1
        return 0
    sql = argv[argv.index('-e') + 1]
    if 'FROM mysql.user' in sql:
        if os.environ.get('MYSQL_LIST_FAIL'):
            sys.stderr.write('ERROR 1045 (28000): Access denied for user root\n')
            return 1
        for user in USERS:
            print("SHOW GRANTS FOR '%s'@'%%';" % user)
        return 0
    if sql.startswith('SHOW GRANTS FOR'):
        user = sql.split("'")[1]
        if user == os.environ.get('MYSQL_GRANT_FAIL'):
            sys.stderr.write('ERROR 1141 (42000): There is no such grant defined for user %s\n' % user)
            return 1
        if user == 'semaphore':
            print('GRANT ALL PRIVILEGES ON `semaphore`.* TO `semaphore`@`%`')
        else:
            print('GRANT USAGE ON *.* TO `%s`@`%%`' % user)
        return 0
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

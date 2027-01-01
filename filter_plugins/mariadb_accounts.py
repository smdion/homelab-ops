"""Which lines of a MariaDB accounts file a restore runs (tasks/db/db_restore_accounts.yaml).

The file is the output of SHOW GRANTS for every account (tasks/db/db_dump_grants.yaml), one statement a line:

    GRANT USAGE ON *.* TO `app`@`%` IDENTIFIED BY PASSWORD '*HASH';
    GRANT ALL PRIVILEGES ON `app`.* TO `app`@`%`;
    GRANT SELECT ON `other`.`table` TO `app`@`%`;

An account the server already has is left alone: running its lines would put an old password back. An account with a right
on a table of a database that is not there is left out too, so that the restore of that database still creates it whole.
"""

import re

NAME = r'`((?:[^`]|``)*)`'
ACCOUNT = re.compile(r' (?:TO|FOR) %s@%s(?= |;|$)' % (NAME, NAME))
TABLE = re.compile(r' ON %s\.%s TO ' % (NAME, NAME))


def _plain(name):
    return name.replace('``', '`')


def mariadb_accounts(text, accounts, tables):
    """{'sql', 'created', 'waiting', 'gone'} for the accounts file `text`.

    accounts -- 'user@host' of every account the server has
    tables   -- 'database.table' of every table and view it has, and 'database.' of every database
    created  -- the accounts `sql` creates; waiting -- those left out until their database is there
    gone     -- rights left out because the table no longer exists in a database that does
    """
    accounts, tables = set(accounts), set(tables)
    lines, waiting, gone = [], [], []
    for line in (text or '').splitlines():
        line = line.strip()
        if not line:
            continue
        found = ACCOUNT.search(line)
        if not found:
            # never the line itself: it can hold a password hash
            raise ValueError('mariadb_accounts: a line of the accounts file names no account')
        account = '%s@%s' % (_plain(found.group(1)), _plain(found.group(2)))
        if account in accounts:
            continue
        on = TABLE.search(line)
        if on:
            database, table = _plain(on.group(1)), _plain(on.group(2))
            if database + '.' not in tables:
                waiting.append(account)
            elif '%s.%s' % (database, table) not in tables:
                gone.append('%s on %s.%s' % (account, database, table))
                continue
        lines.append((account, line))
    lines = [(account, line) for account, line in lines if account not in waiting]
    return {'sql': '\n'.join(line for _, line in lines),
            'created': list(dict.fromkeys(account for account, _ in lines)),
            'waiting': list(dict.fromkeys(waiting)),
            'gone': [g for g in gone if g.split(' on ')[0] not in waiting]}


class FilterModule:
    def filters(self):
        return {'mariadb_accounts': mariadb_accounts}

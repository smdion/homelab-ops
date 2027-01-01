"""filter_plugins/mariadb_accounts.py: which accounts of a MariaDB accounts file a restore creates."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'filter_plugins'))
from mariadb_accounts import mariadb_accounts  # noqa: E402

FILE = """GRANT USAGE ON *.* TO `app`@`%` IDENTIFIED BY PASSWORD '*AA';
GRANT ALL PRIVILEGES ON `app`.* TO `app`@`%`;
GRANT USAGE ON *.* TO `reader`@`10.0.0.%` IDENTIFIED BY PASSWORD '*BB';
GRANT SELECT ON `logs`.`backups` TO `reader`@`10.0.0.%`;
GRANT SELECT ON `logs`.`dropped` TO `reader`@`10.0.0.%`;
"""
TABLES = ['app.', 'logs.', 'logs.backups']


def test_a_new_server_gets_every_account():
    out = mariadb_accounts(FILE, ['root@%'], TABLES)
    assert out['created'] == ['app@%', 'reader@10.0.0.%'] and out['waiting'] == []
    # a right on a dropped table would stop the whole load
    assert out['sql'].splitlines() == FILE.splitlines()[:4]
    assert out['gone'] == ['reader@10.0.0.% on logs.dropped']


def test_an_existing_account_is_left_alone():
    out = mariadb_accounts(FILE, ['app@%', 'reader@10.0.0.%'], TABLES)
    assert out == {'sql': '', 'created': [], 'waiting': [], 'gone': []}
    # the same name from another address is another account
    assert mariadb_accounts(FILE, ['app@localhost'], TABLES)['created'][0] == 'app@%'


def test_an_account_waits_for_the_database_it_has_a_right_in():
    # created without that right it would count as there, and the restore of `logs` would never complete it
    out = mariadb_accounts(FILE, [], ['app.'])
    assert out['created'] == ['app@%'] and out['waiting'] == ['reader@10.0.0.%'] and out['gone'] == []
    assert 'reader' not in out['sql']


def test_a_line_without_an_account_is_refused_without_showing_it():
    with pytest.raises(ValueError) as e:
        mariadb_accounts("GRANT something IDENTIFIED BY PASSWORD '*SECRET'", [], [])
    assert 'SECRET' not in str(e.value)


def test_an_empty_file_creates_nothing():
    assert mariadb_accounts('', ['root@%'], TABLES)['sql'] == ''

"""A deleted AMP server's last backup is not "stale" (Icarus01, 2026-12-27).

The view's own condition (the still_exists macro in templates/attention/attention.sql.j2) is rendered and runs in SQLite;
only the MariaDB date arithmetic is replaced. The names the health run writes (tasks/health/sync_amp_servers.yaml) must
be the names backup_hosts.yaml logs, or a live server would look deleted.
"""

import re
import sqlite3

import jinja2
import pytest
import yaml
from conftest import ROOT

SQL = (ROOT / 'templates/attention/attention.sql.j2').read_text()
SYNC = yaml.safe_load((ROOT / 'tasks/health/sync_amp_servers.yaml').read_text())[0]['block']
AMP = 'amp.lan'


def _condition(alias):
    out = str(jinja2.Environment().from_string(SQL).make_module(_vars()).still_exists(alias))
    out, n = re.subn(r'UTC_TIMESTAMP\(\) - INTERVAL 2 DAY', '8', out)   # "now" is day 10
    assert n == 1
    return out


def _vars():
    health = yaml.safe_load((ROOT / 'vars/configs/health.yaml').read_text())
    return {**{k: v for k, v in health.items() if not isinstance(v, str)}, 'controller_fqdn': 'c.lan',
            'semaphore_db_name': 's', 'health_update_stale_days': 8, 'health_backup_stale_days': 10}


@pytest.mark.parametrize('listed, synced, shown', [
    (['ADS01'], 10, ['ADS01', 'core']),              # Icarus01 was deleted: gone from the list
    (['ADS01', 'Icarus01'], 10, ['ADS01', 'Icarus01', 'core']),
    (['ADS01'], 7, ['ADS01', 'Icarus01', 'core']),   # an old list proves nothing
    ([], 10, ['ADS01', 'Icarus01', 'core']),         # no list: judged by age, as before
])
def test_only_a_current_list_drops_a_deleted_server(listed, synced, shown):
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE backups (hostname, backup_level, application)')
    db.execute('CREATE TABLE estate_apps (hostname, backup_level, application, synced_at)')
    db.executemany('INSERT INTO backups VALUES (?,?,?)',
                   [(AMP, 'instance', 'ADS01'), (AMP, 'instance', 'Icarus01'), ('core.lan', 'stack', 'core')])
    db.executemany('INSERT INTO estate_apps VALUES (?,?,?,?)', [(AMP, 'instance', a, synced) for a in listed])
    got = db.execute('SELECT application FROM backups b WHERE %s ORDER BY 1' % _condition('b')).fetchall()
    assert [r[0] for r in got] == shown


def test_both_stale_backup_queries_use_it():
    assert len(re.findall(r"AND \{\{ still_exists\('b2?'\) \}\}", SQL)) == SQL.count('attention_backup_retired_days | int')


def test_the_schema_splits_into_whole_statements():
    """setup_attention.yaml drops whole-line comments, then splits on semicolons."""
    sql = re.sub(r'(?m)^[ \t]*--[^\n]*$', '', jinja2.Environment().from_string(SQL).render(_vars()))
    statements = [s.strip() for s in sql.split(';') if s.strip()]
    assert all(re.match(r'(SET NAMES|CREATE|DROP|ALTER) ', s) for s in statements), [s[:60] for s in statements]
    assert any(s.startswith('CREATE TABLE IF NOT EXISTS estate_apps') for s in statements)


def test_names_match_what_the_backup_logs():
    insert = next(t for t in SYNC if 'ansible.mariadb.mariadb_query' in t)['ansible.mariadb.mariadb_query']['query'][1]
    assert '{{ _amp_cfg.backup_name }} — {{ n' in insert
    backup = (ROOT / 'backup_hosts.yaml').read_text()
    assert 'log_application: "{{ backup_name }} — {{ _amp_result.instance }}"' in backup
    assert '/.ampdata/instances"' in backup

"""maintain_logging_db.yaml default (Cleanup) run: only SUPERSEDED failures are deleted (owner decision 2026-12-09).

The DELETE statements are read from the playbook and run, as written, on SQLite with sample rows (no MariaDB can
run in CI). They use only SQL both engines accept: EXISTS with a correlated subquery on the same table (MariaDB
since 10.3.1), COALESCE, SUBSTR. The one MariaDB-only statement, the latest-run cutoff
(MAX(timestamp) - INTERVAL 10 MINUTE), is passed in here as the value it returns.
"""

import sqlite3
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PLAYBOOK = ROOT / 'maintain_logging_db.yaml'

SCHEMA = """
CREATE TABLE updates (id INTEGER PRIMARY KEY, application TEXT, hostname TEXT, version TEXT, timestamp TEXT,
                      status TEXT NOT NULL DEFAULT 'success', last_seen TEXT);
CREATE TABLE maintenance (id INTEGER PRIMARY KEY, application TEXT NOT NULL, hostname TEXT NOT NULL,
                          type TEXT NOT NULL, subtype TEXT NOT NULL, status TEXT NOT NULL, timestamp TEXT);
CREATE TABLE backups (id INTEGER PRIMARY KEY, application TEXT, hostname TEXT, file_name TEXT, file_size REAL,
                      timestamp TEXT);
CREATE TABLE health_checks (id INTEGER PRIMARY KEY, hostname TEXT NOT NULL, check_name TEXT NOT NULL,
                            check_status TEXT NOT NULL, check_value TEXT, check_detail TEXT, timestamp TEXT);
"""

D = '2026-12-0%d 07:00:00'

# (id, ..., kept?) — the last value is what must survive the cleanup
UPDATES = [
    (1, 'app1', 'h1', 'v1', D % 1, 'failed', None, False),    # a newer success (id 2): superseded
    (2, 'app1', 'h1', 'v2', D % 3, 'success', None, True),
    (3, 'app2', 'h1', 'v2', D % 5, 'failed', None, True),     # the only success (id 4) is older: still failing
    (4, 'app2', 'h1', 'v1', D % 2, 'success', None, True),
    (5, 'app3', 'h2', 'v1', D % 1, 'failed', None, True),     # success on another host (id 6) does not count
    (6, 'app3', 'h3', 'v1', D % 4, 'success', None, True),
    (7, 'app4', 'h1', 'v1', D % 1, 'failed', D % 6, True),    # last seen failing after the success (id 8)
    (8, 'app4', 'h1', 'v0', D % 4, 'success', None, True),
    (9, 'app5', 'h1', 'v1', D % 1, 'failed', None, True),     # only newer failures (id 10)
    (10, 'app5', 'h1', 'v2', D % 2, 'failed', None, True),
    (11, None, 'h1', 'v1', D % 1, 'failed', None, True),      # NULL key never matches
    (12, None, 'h1', 'v2', D % 2, 'success', None, True),
]
MAINTENANCE = [
    (1, 'Docker', 'h1', 'Local', 'Prune', 'failed', D % 1, False),   # newer success, same key
    (2, 'Docker', 'h1', 'Local', 'Prune', 'success', D % 2, True),
    (3, 'Docker', 'h1', 'Local', 'Update', 'failed', D % 1, True),   # success only for another subtype
    (4, 'PVE', 'h2', 'Local', 'Cleanup', 'failed', D % 1, True),     # newer warning is not a success
    (5, 'PVE', 'h2', 'Local', 'Cleanup', 'warning', D % 2, True),
    (6, 'PVE', 'h2', 'Local', 'Cleanup', 'failed', D % 3, True),     # latest row failed
]
BACKUPS = [
    (1, 'db', 'h1', 'db-1.sql', 0, D % 1, False),          # newer non-empty backup
    (2, 'db', 'h1', 'db-2.sql', 12.5, D % 2, True),
    (3, 'web', 'h1', 'web-1.tgz', 0, D % 1, True),         # newer one FAILED_ (non-empty) is not a success
    (4, 'web', 'h1', 'FAILED_web-2.tgz', 3.0, D % 2, True),
    (5, 'app', 'h2', 'app-1.tgz', 5.0, D % 1, True),
    (6, 'app', 'h2', 'app-2.tgz', 0, D % 2, True),         # the latest backup is empty
    (7, 'cfg', 'h3', 'cfg-1.tgz', 0, D % 1, True),         # a good backup of ANOTHER app only
    (8, 'other', 'h3', 'other-1.tgz', 1.0, D % 2, True),
]
LATEST = '2026-12-09 07:00:00'
CUTOFF = '2026-12-09 06:50:00'    # what the cutoff query returns for LATEST
HEALTH = [
    (1, 'h1', 'disk_space', 'warning', D % 7, False),             # ok the next day
    (2, 'h1', 'disk_space', 'ok', D % 8, True),
    (3, 'h1', 'docker_health', 'critical', D % 8, True),          # still critical in the latest run
    (4, 'h1', 'docker_health', 'critical', LATEST, True),
    (5, 'h2', 'ssl_cert', 'warning', D % 8, True),                # the ok is older
    (6, 'h2', 'ssl_cert', 'ok', D % 7, True),
    (7, 'h3', 'smart_health', 'critical', '2026-12-09 06:55:00', True),   # in the latest run's window: kept even
    (8, 'h3', 'smart_health', 'ok', LATEST, True),                         # though an ok row is newer
    (9, 'h4', 'beszel_monitoring', 'check_warning', D % 7, True),  # not a warning/critical row: never purged
    (10, 'h4', 'beszel_monitoring', 'ok', D % 8, True),
    (11, 'h5', 'zfs_pool', 'critical', D % 6, False),             # warning then critical, both superseded
    (12, 'h5', 'zfs_pool', 'warning', D % 7, False),
    (13, 'h5', 'zfs_pool', 'ok', LATEST, True),
    (14, 'h6', 'memory', 'warning', D % 8, True),                 # the ok is for another host
    (15, 'h7', 'memory', 'ok', LATEST, True),
]


def _purge_items():
    plays = yaml.safe_load(PLAYBOOK.read_text())
    out = []

    def walk(tasks):
        for t in tasks:
            if t.get('name') == 'Purge superseded failure records':
                out.extend(t['loop'])
            walk(t.get('block', []))
    for play in plays:
        walk(play.get('tasks', []))
    assert out, 'Purge superseded failure records not found'
    return out


def _db():
    con = sqlite3.connect(':memory:')
    con.executescript(SCHEMA)
    con.executemany('INSERT INTO updates VALUES (?, ?, ?, ?, ?, ?, ?)', [r[:-1] for r in UPDATES])
    con.executemany('INSERT INTO maintenance VALUES (?, ?, ?, ?, ?, ?, ?)', [r[:-1] for r in MAINTENANCE])
    con.executemany('INSERT INTO backups VALUES (?, ?, ?, ?, ?, ?)', [r[:-1] for r in BACKUPS])
    con.executemany('INSERT INTO health_checks (id, hostname, check_name, check_status, timestamp) '
                    'VALUES (?, ?, ?, ?, ?)', [r[:-1] for r in HEALTH])
    return con


def _run(con, cutoff=CUTOFF):
    for item in _purge_items():
        args = [cutoff if '_latest_health_run' in str(a) else a for a in item['args']]
        con.execute(item['query'].replace('%s', '?'), args)


def _ids(con, table):
    return sorted(r[0] for r in con.execute('SELECT id FROM %s' % table))


@pytest.mark.parametrize('table,rows', [('updates', UPDATES), ('maintenance', MAINTENANCE), ('backups', BACKUPS),
                                        ('health_checks', HEALTH)])
def test_only_superseded_rows_are_deleted(table, rows):
    con = _db()
    _run(con)
    assert _ids(con, table) == sorted(r[0] for r in rows if r[-1])


def test_idempotent():
    con = _db()
    _run(con)
    before = {t: _ids(con, t) for t in ('updates', 'maintenance', 'backups', 'health_checks')}
    _run(con)
    assert {t: _ids(con, t) for t in before} == before


def test_no_health_rows_deletes_no_health_rows():
    """An empty health_checks table: the cutoff query returns NULL, and NULL matches no row."""
    con = _db()
    _run(con, cutoff=None)
    assert _ids(con, 'health_checks') == sorted(r[0] for r in HEALTH)


def test_statement_shape():
    items = {i['table']: i for i in _purge_items()}
    assert sorted(items) == ['backups', 'health_checks', 'maintenance', 'updates']
    for table, item in items.items():
        q = item['query']
        assert q.startswith('DELETE FROM %s\n' % table) or q.startswith('DELETE FROM %s ' % table)
        assert 'EXISTS (SELECT 1 FROM %s s' % table in q, 'every delete needs a newer success of the same key'
        assert 'UTC_TIMESTAMP' not in q and 'INTERVAL' not in q
    assert items['health_checks']['args'] == ["{{ _latest_health_run.query_result[0][0].cutoff }}"]
    text = PLAYBOOK.read_text()
    assert "MAX(timestamp) - INTERVAL 10 MINUTE" in text


def test_header_kept():
    """The Semaphore description (one-line summary), the schedule exemptions and the other modes are unchanged."""
    lines = PLAYBOOK.read_text().splitlines()
    assert lines[3:6] == ['# Schedule-exempt: Purge All', '# Schedule-exempt: Retention',
                          '# Purge failure and stale records from ansible_logging, or prune it to its retention window.']
    text = PLAYBOOK.read_text()
    assert '- "TRUNCATE TABLE health_checks"' in text
    assert '- "DELETE FROM health_checks WHERE timestamp < UTC_TIMESTAMP() - INTERVAL %s DAY"' in text

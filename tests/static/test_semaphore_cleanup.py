"""maintain_semaphore.yaml never deletes a template's newest real run: Needs Attention (failed_run, stale_schedule) reads
it. A dry run is not a real one.

The failed-run DELETE is read from the playbook and run, as written, on SQLite. The download one uses MariaDB-only
syntax (a multi-table DELETE), so only its guard is checked.
"""

import sqlite3
from pathlib import Path

import yaml

PLAYBOOK = Path(__file__).resolve().parents[2] / 'maintain_semaphore.yaml'
NEWEST = ("NOT IN (SELECT id FROM (SELECT MAX(id) AS id FROM task WHERE INSTR(COALESCE(params, ''), '\"dry_run\":true') = 0 "
          "GROUP BY template_id) AS newest)")
DRY = '{"diff":true,"dry_run":true}'

# (id, template_id, status, params, kept?)
TASKS = [
    (1, 10, 'error', '{}', False),      # fixed by run 2
    (2, 10, 'success', '{}', True),
    (3, 20, 'success', '{}', True),
    (4, 20, 'error', '{}', False),      # failed again in run 5
    (5, 20, 'error', None, True),       # not fixed: stays listed
    (6, 30, 'stopped', '{}', True),     # its only run
    (7, 40, 'stopped', '{}', False),    # run 8 is under way and decides
    (8, 40, 'running', '{}', True),
    (9, 50, 'error', '{}', True),       # run 10 was a dry run: it fixed nothing
    (10, 50, 'success', DRY, True),
    (11, 60, 'success', '{}', True),
    (12, 60, 'error', DRY, False),      # a failed dry run is nobody's newest run
]


def _queries():
    tasks = yaml.safe_load(PLAYBOOK.read_text())[0]['tasks']
    block = next(t['block'] for t in tasks if 'block' in t)
    return [t['ansible.mariadb.mariadb_query']['query'] for t in block if t['name'].startswith('Delete ')]


def test_failed_runs_go_only_when_a_newer_run_exists():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE task (id INTEGER PRIMARY KEY, template_id INTEGER, status TEXT, params TEXT)')
    db.executemany('INSERT INTO task VALUES (?, ?, ?, ?)', [t[:4] for t in TASKS])
    db.execute(_queries()[0])
    assert [r[0] for r in db.execute('SELECT id FROM task ORDER BY id')] == [t[0] for t in TASKS if t[4]]


def test_every_delete_keeps_the_newest_run():
    queries = _queries()
    assert len(queries) == 2
    for query in queries:
        assert NEWEST in ' '.join(query.split())

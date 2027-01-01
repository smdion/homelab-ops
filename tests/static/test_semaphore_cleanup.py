"""The clean-up of Semaphore's history never deletes a template's newest real run: Needs Attention (failed_run,
stale_schedule) reads it. A dry run is not a real one. And it only runs when asked.

The failed-run DELETE is read from the task file and run, as written, on SQLite. The download one uses MariaDB-only
syntax (a multi-table DELETE), so only its guard is checked.
"""

import sqlite3
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
TASK_FILE = 'tasks/db/clean_semaphore_history.yaml'
REAL = '{{ semaphore_real_run_sql }}'
NEWEST = 'NOT IN (SELECT id FROM (SELECT MAX(t.id) AS id FROM task t WHERE %s GROUP BY t.template_id) AS newest)' % REAL
DRY = '{"diff":true,"dry_run":true}'

# (id, template_id, status, params, kept?). The other ways to ask for a dry run: filter_plugins/test_attention_dry_runs.py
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
    tasks = yaml.safe_load((ROOT / TASK_FILE).read_text())
    return [t['ansible.mariadb.mariadb_query']['query'] for t in tasks if t['name'].startswith('Delete ')]


def test_the_scheduled_run_leaves_semaphore_alone():
    tasks = yaml.safe_load((ROOT / 'maintain_run_history.yaml').read_text())[0]['tasks']
    block = next(t['block'] for t in tasks if 'block' in t)
    include, = [t for t in block if t.get('ansible.builtin.include_tasks') == TASK_FILE]
    assert include['when'] == "semaphore_history | default('') == 'yes'"


def test_failed_runs_go_only_when_a_newer_run_exists():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE task (id INTEGER PRIMARY KEY, template_id INTEGER, status TEXT, params TEXT, environment, arguments,'
               " start DEFAULT '10:00')")
    db.executemany('INSERT INTO task (id, template_id, status, params) VALUES (?, ?, ?, ?)', [t[:4] for t in TASKS])
    real = yaml.safe_load((ROOT / 'group_vars/all/42_semaphore.yaml').read_text())['semaphore_real_run_sql']
    db.execute(_queries()[0].replace(REAL, real))
    assert [r[0] for r in db.execute('SELECT id FROM task ORDER BY id')] == [t[0] for t in TASKS if t[4]]


def test_every_delete_keeps_the_newest_run():
    queries = _queries()
    assert len(queries) == 2
    for query in queries:
        assert NEWEST in ' '.join(query.split())

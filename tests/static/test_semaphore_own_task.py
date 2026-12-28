"""A run looks itself up in the Semaphore DB by its own task id, never as "the newest task".

Schedules start several tasks in the same second, so the newest task is often another job: its arguments were then
logged for this run (pre_task_assertions.yaml), and its history was cleaned instead (clean_semaphore_tasks.yaml).
The lookups are read from the task files and run, as written, on SQLite.
"""

import re
import sqlite3
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
MODULE = 'ansible.mariadb.mariadb_query'
LOOKUPS = [
    ('tasks/common/pre_task_assertions.yaml', '_semaphore_args_result', '["-e", "mine=1"]'),
    ('tasks/common/clean_semaphore_tasks.yaml', '_clean_tpl_result', 47),
]


def _lookup(path, register):
    tasks = yaml.safe_load((ROOT / path).read_text())
    return next(t for t in tasks if t.get('register') == register)


@pytest.mark.parametrize('path, register, expected', LOOKUPS)
def test_lookup_finds_this_run_when_another_task_is_newer(path, register, expected):
    task = _lookup(path, register)
    assert task[MODULE]['positional_args'] == ['{{ _semaphore_task_id }}']
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE task (id INTEGER PRIMARY KEY, template_id INTEGER, arguments TEXT)')
    db.executemany('INSERT INTO task VALUES (?, ?, ?)', [(100, 47, '["-e", "mine=1"]'), (101, 96, '["-e", "other=1"]')])
    assert db.execute(task[MODULE]['query'].replace('%s', '?'), (100,)).fetchall() == [(expected,)]


@pytest.mark.parametrize('path, register, expected', LOOKUPS)
def test_lookup_is_skipped_without_a_task_id(path, register, expected):
    assert "(_semaphore_task_id | default('') | string) is match('^[0-9]+$')" in _lookup(path, register)['when']


def test_no_task_file_guesses_the_current_task():
    guess = re.compile(r'FROM\s+task\s+ORDER\s+BY\s+id\s+DESC\s+LIMIT\s+1', re.IGNORECASE)
    files = [*ROOT.glob('*.yaml'), *(ROOT / 'tasks').rglob('*.yaml'), *(ROOT / 'roles').rglob('*.yaml')]
    assert files
    assert [str(f.relative_to(ROOT)) for f in files if guess.search(f.read_text())] == []

"""A dry run is no result: a failed one is not a problem, and a successful one does not clear a real failure.

Four failed dry runs stood on Needs Attention as failed jobs (2026-12-29). The view's own SQL runs in SQLite.
"""

import sqlite3

import pytest
import yaml
from conftest import ROOT
from test_attention_removed_apps import _attention_source

DRY = '{"diff":true,"dry_run":true}'


@pytest.mark.parametrize('runs, listed', [
    ([('error', '{}')], [1]),
    ([('success', '{}'), ('error', DRY)], []),
    ([('error', '{}'), ('success', DRY)], [1]),
    ([('error', DRY)], []),
    ([('error', None), ('success', '{}')], []),
    ([('success', ''), ('stopped', '{"debug":true}')], [2]),
    # asked for in the form (Semaphore keeps the answers in `environment`), or with -e
    ([('error', '{}'), ('success', '{}', '{"dry_run":"yes"}')], [1]),
    ([('error', '{}'), ('success', '{}', '{"stack": "infra", "dry_run": "yes"}')], [1]),
    ([('error', '{}'), ('success', '{}', '{"stack":"infra","dry_run":"no"}')], []),
    ([('error', '{}'), ('success', '{}', '', '["-e", "dry_run=yes"]')], [1]),
    ([('error', '{}'), ('success', '{}', None, '["-e", "dry_run=no"]')], []),
    ([('error', '{}', None, '["-e","stack=mealie","--check"]')], []),
    ([('error', '{}'), ('success', '{}', None, '["--check"]')], [1]),
    # stopped while it still waited: it never started, so the run before it decides (2027-01-01)
    ([('success', '{}'), ('stopped', '{}', None, None, None)], []),
    ([('error', '{}'), ('stopped', '{}', None, None, None)], [1]),
])
def test_failed_run(runs, listed):
    sql = _attention_source('failed_run')
    source = 'SELECT t.id FROM s.task t' + sql.split('FROM s.task t', 1)[1]
    db = sqlite3.connect(':memory:')
    db.execute("ATTACH ':memory:' AS s")
    db.execute('CREATE TABLE s.task (id INTEGER PRIMARY KEY, template_id, status, params, environment, arguments, start)')
    db.execute('CREATE TABLE s.project__template (id, name)')
    db.execute("INSERT INTO s.project__template VALUES (7, 'Job')")
    db.executemany('INSERT INTO s.task (template_id, status, params, environment, arguments, start) VALUES (7, ?, ?, ?, ?, ?)',
                   [run + (None, None, '10:00')[len(run) - 2:] for run in runs])
    assert [r[0] for r in db.execute(source)] == listed


def test_the_schedule_source_and_the_health_check_leave_dry_runs_out_too():
    real = yaml.safe_load((ROOT / 'group_vars/all/42_semaphore.yaml').read_text())['semaphore_real_run_sql']
    assert _attention_source('stale_schedule').count(real) == 1
    block = yaml.safe_load((ROOT / 'tasks/health/semaphore_tasks.yaml').read_text())[0]['block']
    queries = [t['ansible.mariadb.mariadb_query']['query'] for t in block if 'ansible.mariadb.mariadb_query' in t]
    assert [q.count('AND {{ semaphore_real_run_sql }}') for q in queries] == [1, 1, 0]   # the last one only reads user names


def test_a_dry_run_neither_adds_a_warning_nor_clears_one():
    """Five warnings of dry runs made the Ansible health check yellow (2026-12-31). Its own query runs in SQLite."""
    real = yaml.safe_load((ROOT / 'group_vars/all/42_semaphore.yaml').read_text())['semaphore_real_run_sql']
    block = yaml.safe_load((ROOT / 'tasks/ansible/ansible_warnings.yaml').read_text())[0]['block']
    query = block[0]['ansible.mariadb.mariadb_query']['query'].replace('{{ semaphore_real_run_sql }}', real)
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE task (id INTEGER PRIMARY KEY, template_id, status, params, environment, arguments, start)')
    db.execute('CREATE TABLE project__template (id, name)')
    db.execute('CREATE TABLE task__output (task_id, output)')
    db.execute("INSERT INTO project__template VALUES (7, 'Job')")
    db.executemany("INSERT INTO task VALUES (?, 7, ?, ?, ?, ?, '10:00')", [
        (1, 'success', '{}', None, None),
        (2, 'success', DRY, None, None),
        (3, 'error', '{}', '{"dry_run":"yes"}', None),
        (4, 'success', '{}', None, '["-e","app=arr","--check"]')])
    db.executemany('INSERT INTO task__output VALUES (?, ?)', [(n, '[WARNING]: odd') for n in (1, 2, 3, 4)])
    assert db.execute(query).fetchall() == [('Job', 1, 1, '[WARNING]: odd')]

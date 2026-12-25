"""Logic review LR-S2: each health run's window starts where the previous run's started.

tasks/health/setup_state.yaml reads the DB clock once (run_start, an hour before it, and the stored last_check) and
maintain_health.yaml's finalize step stores run_start as the next run's last_check. Storing the run's END left a gap:
whatever happened while a run was going (a task that failed, a journal error) was after that run's window and before
the next one's, so it was never reported.
"""

from pathlib import Path

import jinja2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _find(tasks, name):
    for t in tasks:
        if t.get('name') == name:
            return t
        found = _find(t.get('block', []) + t.get('rescue', []), name)
        if found:
            return found
    return None


SETUP = yaml.safe_load((ROOT / 'tasks' / 'health' / 'setup_state.yaml').read_text())
QUERY = _find(SETUP, 'Query last check time')
SET = _find(SETUP, 'Set last check and this run\'s start from DB')
FINALIZE = _find(next(p for p in yaml.safe_load((ROOT / 'maintain_health.yaml').read_text())
                      if p['name'] == 'Check health — aggregate and alert')['tasks'], 'Save health check state to DB')


def _render(expr, row):
    env = jinja2.Environment()
    row_value = env.from_string(SET['vars']['_state_row']).render(
        _state_result={'query_result': [[row]]})
    assert row_value  # the vars expression reads the one row
    return env.from_string(expr).render(_state_row=row)


@pytest.mark.parametrize('stored, want', [('2026-12-25T13:00:01Z', '2026-12-25T13:00:01Z'),
                                          (None, '2026-12-25T16:26:28Z')])
def test_last_check_is_the_stored_value_or_an_hour_before_now(stored, want):
    row = {'run_start': '2026-12-25T17:26:28Z', 'hour_ago': '2026-12-25T16:26:28Z', 'last_check': stored}
    assert _render(SET['ansible.builtin.set_fact']['last_check'], row) == want
    assert _render(SET['ansible.builtin.set_fact']['health_run_start'], row) == '2026-12-25T17:26:28Z'


def test_the_query_always_returns_one_row_from_the_db_clock():
    q = QUERY['ansible.mariadb.mariadb_query']['query']
    assert 'UTC_TIMESTAMP() AS' not in q  # every value is formatted
    assert q.count('UTC_TIMESTAMP()') == 2 and 'INTERVAL 1 HOUR' in q
    assert '(SELECT DATE_FORMAT(last_check' in q  # a sub-select: NULL, not zero rows, when there is no state row
    assert 'positional_args' not in QUERY['ansible.mariadb.mariadb_query']  # single % is right without them
    assert 'now(' not in str(SETUP)  # the controller clock is not used for the window


def test_finalize_stores_the_run_start_not_the_end():
    mod = FINALIZE['ansible.mariadb.mariadb_query']
    assert mod['positional_args'] == ["{{ hostvars['localhost']['health_run_start'] }}"]
    assert 'UTC_TIMESTAMP()' not in mod['query']
    assert "STR_TO_DATE(%s, '%%Y-%%m-%%dT%%H:%%i:%%sZ')" in mod['query']

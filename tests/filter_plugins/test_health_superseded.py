"""filter_plugins/health.py: "a failure is cleared by a later success of the same job" (unsuperseded_failures) and the
row CHECK 1 and CHECK 4 build from it (failures_health_row), unit tests and the real check files.

The call-site tests run the set_fact tasks of tasks/health/01_semaphore_tasks.yaml and 04_failed_maintenance.yaml in
order, with Ansible's own templar, on query results shaped as the queries return them (the queries themselves need
MariaDB and the Semaphore schema, so they are stubbed here).
"""

import json

import health
import pytest
import yaml
from conftest import ROOT, render

TPL = ['template_id']
MAINT = ['application', 'hostname', 'type', 'subtype']


def _task(tid, template, status='error', name=None):
    return {'id': tid, 'template_id': template, 'status': status, 'tpl_alias': name or 'T%d' % template}


def _ids(rows):
    return [r['id'] for r in rows]


# ── unsuperseded_failures: the rule ─────────────────────────────────────────────

@pytest.mark.parametrize('failures,successes,open_ids', [
    # a later success of the same template clears the failure
    ([_task(10, 1)], [_task(11, 1, 'success')], []),
    # no success at all: open
    ([_task(10, 1)], [], [10]),
    # the success came BEFORE the failure: still open
    ([_task(10, 1)], [_task(9, 1, 'success')], [10]),
    # a later success of ANOTHER template does not clear it
    ([_task(10, 1)], [_task(11, 2, 'success')], [10]),
    # the same run (equal order) is not later
    ([_task(10, 1)], [_task(10, 1, 'success')], [10]),
    # multiple failures: only those older than their own template's latest success are cleared
    ([_task(10, 1), _task(12, 1), _task(13, 2), _task(14, 3)],
     [_task(11, 1, 'success'), _task(15, 2, 'success'), _task(5, 3, 'success')], [12, 14]),
    # a later STOPPED run is not a success: the error stays open (as failed_run keeps the template listed)
    ([_task(10, 1)], [_task(11, 1, 'stopped')], [10]),
    # a later failed run clears nothing either
    ([_task(10, 1)], [_task(11, 1, 'error')], [10]),
    # a stopped failure is cleared by a later success, like an error
    ([_task(10, 1, 'stopped')], [_task(11, 1, 'success')], []),
    # error and stopped of one template, then a success between them: only the earlier one clears
    ([_task(10, 1), _task(12, 1, 'stopped')], [_task(11, 1, 'success'), _task(13, 1, 'stopped')], [12]),
    # several successes of one template: the latest counts, whatever the input order
    ([_task(10, 1)], [_task(11, 1, 'success'), _task(3, 1, 'success')], []),
    # a success without a status field counts (the latest-success queries may leave it out)
    ([_task(10, 1)], [{'template_id': 1, 'id': 11}], []),
])
def test_unsuperseded_failures(failures, successes, open_ids):
    assert _ids(health.unsuperseded_failures(failures, successes, TPL, 'id')) == open_ids


def test_unsuperseded_failures_missing_values_never_match():
    """A NULL key or order never matches (the Cleanup's SQL keeps such rows too)."""
    f = [{'id': 10, 'template_id': None}, {'id': None, 'template_id': 1}]
    s = [{'id': 99, 'template_id': None, 'status': 'success'}, {'id': 99, 'template_id': 1, 'status': 'success'},
         {'id': None, 'template_id': 2, 'status': 'success'}]
    assert health.unsuperseded_failures(f, s, TPL, 'id') == f
    assert health.unsuperseded_failures(f, [], 'template_id', 'id') == f
    assert health.unsuperseded_failures([], s, TPL, 'id') == []
    assert health.unsuperseded_failures(None, None, TPL, 'id') == []


def test_unsuperseded_failures_key_compared_as_text():
    """A key read as a number in one query and as text in another still matches."""
    assert health.unsuperseded_failures([_task(10, 1)], [{'template_id': '1', 'id': 11}], TPL, 'id') == []


def _m(app, host, sub, ts, status='failed', typ='Local'):
    return {'application': app, 'hostname': host, 'type': typ, 'subtype': sub, 'ts': '2026-12-09T%s:00Z' % ts,
            'status': status, 'line': '%s on %s (%s/%s)' % (app, host, typ, sub)}


def test_unsuperseded_failures_maintenance_key():
    """CHECK 4: application + hostname + type + subtype, ordered by timestamp (the Cleanup's key and rule)."""
    failures = [_m('Docker', 'h1', 'Prune', '07:00'),     # newer success, same job: cleared
                _m('Docker', 'h1', 'Update', '07:00'),    # success only for another subtype
                _m('Docker', 'h2', 'Prune', '07:00'),     # success only on another host
                _m('PVE', 'h3', 'Cleanup', '07:00'),      # success only of another type
                _m('Apt', 'h4', 'Cleanup', '09:00')]      # the success is older
    successes = [_m('Docker', 'h1', 'Prune', '08:00', 'success'),
                 _m('Docker', 'h1', 'Prune', '06:00', 'success'),
                 _m('PVE', 'h3', 'Cleanup', '08:00', 'success', typ='Servers'),
                 _m('Apt', 'h4', 'Cleanup', '08:00', 'success')]
    got = health.unsuperseded_failures(failures, successes, MAINT, 'ts')
    assert [f['line'] for f in got] == [f['line'] for f in failures[1:]]


# ── failures_health_row ────────────────────────────────────────────────────────

def test_failures_health_row():
    a, b, c = _task(1, 1, name='A'), _task(2, 2, name='B'), _task(3, 3, name='C')
    row = health.failures_health_row
    assert row([], [], 'semaphore_tasks', 'tpl_alias', 'critical') == {
        'check_name': 'semaphore_tasks', 'status': 'ok', 'value': '0 failed', 'detail': 'no failures'}
    assert row([a, b], [a, b], 'semaphore_tasks', 'tpl_alias', 'critical') == {
        'check_name': 'semaphore_tasks', 'status': 'critical', 'value': '2 failed', 'detail': 'A, B'}
    assert row([a, b], [], 'semaphore_tasks', 'tpl_alias', 'critical') == {
        'check_name': 'semaphore_tasks', 'status': 'ok', 'value': '0 failed',
        'detail': '2 failed since last check, all superseded by later successful runs: A, B'}
    assert row([a, b, c], [b], 'semaphore_tasks', 'tpl_alias', 'critical') == {
        'check_name': 'semaphore_tasks', 'status': 'critical', 'value': '1 failed',
        'detail': 'B (2 more superseded by later successful runs: A, C)'}
    m1, m2 = _m('Docker', 'h1', 'Prune', '07:00'), _m('PVE', 'h2', 'Cleanup', '07:00')
    assert row([m1, m2], [m2], 'failed_maintenance', 'line', 'warning', ' | ') == {
        'check_name': 'failed_maintenance', 'status': 'warning', 'value': '1 failed',
        'detail': 'PVE on h2 (Local/Cleanup) (1 more superseded by later successful runs: Docker on h1 (Local/Prune))'}
    assert row([{'id': 1}], [{'id': 1}], 'semaphore_tasks', 'tpl_alias', 'critical')['detail'] == 'Unknown'


def test_no_item_rule_for_these_checks():
    """Neither row goes through health_alert_plan (each new failure is alerted by the check itself), so they have no
    item rule whose identities the new detail could change."""
    assert health.health_items('A, B', 'semaphore_tasks') is None
    assert health.health_items('a | b', 'failed_maintenance') is None


# ── the real check files ──────────────────────────────────────────────────────

def _run_check(path, variables):
    """Run the set_fact tasks of the check's block in order; the registered query results are in ``variables``."""
    variables = dict(variables, play1_health_results=[])
    block = yaml.safe_load((ROOT / path).read_text())[0]['block']
    for task in block:
        facts = task.get('ansible.builtin.set_fact')
        if facts is None:
            continue
        templates = dict(task.get('vars') or {})
        for k, v in facts.items():
            value = render(v, variables, templates) if isinstance(v, str) else v
            if isinstance(value, str):
                value = value.strip()
                if value[:1] in '[{':
                    value = yaml.safe_load(value)
            variables[k] = json.loads(json.dumps(value))
    rows = variables['play1_health_results']
    assert len(rows) == 1
    return rows[0], variables


def _q(rows):
    return {'query_result': [rows]}


SKIPPED = {'skipped': True, 'changed': False}


def _sem(failures, successes=None, users=None):
    return _run_check('tasks/health/01_semaphore_tasks.yaml', {
        'last_check': '2026-12-09T07:00:00Z', 'project_id': 1,
        '_failed_tasks_result': _q(failures),
        '_task_successes_result': SKIPPED if successes is None else _q(successes),
        '_task_users_result': SKIPPED if users is None else users,
    })


def _sem_task(tid, template, name, user_id=None):
    return {'id': tid, 'template_id': template, 'status': 'error', 'user_id': user_id, 'tpl_alias': name,
            'tpl_playbook': 'build_ubuntu.yaml', 'start': '2026-12-09T08:00:00Z', 'end': '2026-12-09T08:10:00Z'}


def test_semaphore_check_no_failures():
    row, v = _sem([])
    assert row == {'check_name': 'semaphore_tasks', 'status': 'ok', 'value': '0 failed', 'detail': 'no failures'}
    assert v['new_failures'] == [] and v['open_failures'] == []


def test_semaphore_check_superseded_build():
    """The case that started this: a Build failure, then later Build runs succeeded."""
    fail = _sem_task(100, 7, 'Build — Ubuntu [VM]')
    row, v = _sem([fail], [{'template_id': 7, 'id': 104, 'status': 'success'},
                           {'template_id': 9, 'id': 90, 'status': 'success'}])
    assert row == {'check_name': 'semaphore_tasks', 'status': 'ok', 'value': '0 failed',
                   'detail': '1 failed since last check, all superseded by later successful runs: Build — Ubuntu [VM]'}
    assert _ids(v['new_failures']) == [100]
    assert v['open_failures'] == []                  # nothing to alert


def test_semaphore_check_open_and_user_names():
    fails = [_sem_task(100, 7, 'Build — Ubuntu [VM]', user_id=2), _sem_task(101, 8, 'Backup — Hosts [All]'),
             _sem_task(102, 9, 'Deploy — Docs [Site]', user_id=5)]
    users = _q([{'user_id': 2, 'user_name': 'Owner'}])
    row, v = _sem(fails, [{'template_id': 7, 'id': 99, 'status': 'success'},
                          {'template_id': 9, 'id': 103, 'status': 'success'}], users)
    assert row == {'check_name': 'semaphore_tasks', 'status': 'critical', 'value': '2 failed',
                   'detail': 'Build — Ubuntu [VM], Backup — Hosts [All] (1 more superseded by later successful '
                             'runs: Deploy — Docs [Site])'}
    names = {f['id']: f.get('user_name') for f in v['new_failures']}
    assert names == {100: 'Owner', 101: None, 102: 'user #5'}   # 101: scheduled, the alert says Scheduler / API


def test_semaphore_check_user_lookup_failed():
    fails = [_sem_task(100, 7, 'Build — Ubuntu [VM]', user_id=2)]
    row, v = _sem(fails, [], {'failed': True, 'msg': 'SELECT command denied'})
    assert row['status'] == 'critical'
    assert v['new_failures'][0]['user_name'] == 'user #2'


def _maint(failures, successes=None):
    return _run_check('tasks/health/04_failed_maintenance.yaml', {
        'last_check': '2026-12-09T07:00:00Z',
        '_failed_maintenance_result': _q(failures),
        '_maintenance_successes_result': SKIPPED if successes is None else _q(successes),
    })


def test_maintenance_check_rows():
    row, v = _maint([])
    assert row == {'check_name': 'failed_maintenance', 'status': 'ok', 'value': '0 failed', 'detail': 'no failures'}
    assert v['failed_maintenance_open'] == []

    f1, f2 = _m('Docker', 'h1', 'Prune', '08:00'), _m('PVE', 'h2', 'Cleanup', '08:00')
    for f in (f1, f2):
        del f['status']                       # the failures query does not select it
    s1 = _m('Docker', 'h1', 'Prune', '09:00', 'success')
    row, v = _maint([f1, f2], [s1])
    assert row == {'check_name': 'failed_maintenance', 'status': 'warning', 'value': '1 failed',
                   'detail': 'PVE on h2 (Local/Cleanup) (1 more superseded by later successful runs: Docker on h1 '
                             '(Local/Prune))'}
    assert [f['line'] for f in v['failed_maintenance_open']] == [f2['line']]   # only this one is alerted

    row, _ = _maint([f1], [s1])
    assert row == {'check_name': 'failed_maintenance', 'status': 'ok', 'value': '0 failed',
                   'detail': '1 failed since last check, all superseded by later successful runs: '
                             'Docker on h1 (Local/Prune)'}


def test_check_files_use_the_shared_rule():
    """Both checks decide with the one filter, with the keys Needs Attention and the Cleanup use."""
    sem = (ROOT / 'tasks/health/01_semaphore_tasks.yaml').read_text()
    maint = (ROOT / 'tasks/health/04_failed_maintenance.yaml').read_text()
    assert "unsuperseded_failures(_task_successes, ['template_id'], 'id')" in sem
    assert "unsuperseded_failures(_successes, ['application', 'hostname', 'type', 'subtype'], 'ts')" in maint
    assert 'ansible.builtin.uri' not in sem, 'CHECK 1 reads the Semaphore DB, not the API (its last-20 window)'
    assert "t.status = 'error'" in sem and "t.status = 'success'" in sem


def test_only_open_failures_are_alerted():
    """2026-12-27: a health run alerted a failure 80 minutes old whose re-run had already succeeded."""
    for path, fact in (('01_semaphore_tasks', 'open_failures'), ('04_failed_maintenance', 'failed_maintenance_open')):
        block = yaml.safe_load((ROOT / ('tasks/health/%s.yaml' % path)).read_text())[0]['block']
        (alert,) = [t for t in block if t.get('ansible.builtin.include_tasks') == 'tasks/common/notify.yaml']
        assert alert['when'] == fact + ' | length > 0'
        assert alert.get('loop', '{{ %s }}' % fact) == '{{ %s }}' % fact

"""Needs Attention says what is really wrong (owner, 2026-12-29).

Three database backups were called "stuck?" hours after their schedule had changed from weekly to nightly, and a host
with paused updates was told "the next update run reboots it".
"""

import re
import sqlite3
from datetime import datetime

import pytest
import yaml
from conftest import ROOT, as_data, call_site, render
from test_attention_removed_apps import _attention_source

NOW = '2027-01-20 12:00:00'
NIGHTLY, WEEKLY, ON_COMMIT = '15 0 * * *', '0 3 * * 0', '*/5 * * * *'
QUARTERLY = '0 10 14 1,4,7,10 *'
CHECK = 'tasks/health/reboot_pending.yaml'


def _hours(start, end):
    return int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() // 3600)


def _substring_index(text, sep, n):
    parts = text.split(sep)
    return sep.join(parts[:n] if n > 0 else parts[n:])


@pytest.mark.parametrize('cron, last_run, events, listed', [
    (NIGHTLY, '2027-01-17 06:15:00', [], True),
    (NIGHTLY, '2027-01-19 06:15:00', [], False),
    # weekly until today, nightly from tonight: no run was missed
    (NIGHTLY, '2027-01-17 06:15:00', [(5, 'Schedule ID 5 updated', '2027-01-20 09:00:00')], False),
    # changed long ago, and it has not run since
    (NIGHTLY, '2027-01-10 06:15:00', [(5, 'Schedule ID 5 updated', '2027-01-15 09:00:00')], True),
    # an old change never hides a newer run, nor makes it look old
    (NIGHTLY, '2027-01-19 06:15:00', [(5, 'Schedule ID 5 created', '2026-03-04 00:36:00')], False),
    # another schedule, or a template that happens to have this schedule's number
    (NIGHTLY, '2027-01-17 06:15:00', [(6, 'Schedule ID 6 updated', '2027-01-20 09:00:00'),
                                      (5, 'Template ID 5 created', '2027-01-20 09:00:00')], True),
    (WEEKLY, '2027-01-14 09:00:00', [], False),
    (WEEKLY, '2027-01-10 09:00:00', [], True),
    # four times a year: three months without a run are normal
    (QUARTERLY, '2026-10-20 15:00:00', [], False),
    (QUARTERLY, '2026-10-14 15:00:00', [], True),
    (ON_COMMIT, '2027-01-10 09:00:00', [], False),   # it waits for a commit, and there was none
])
def test_stale_schedule(cron, last_run, events, listed):
    sql = re.sub(r' - INTERVAL \d+ DAY', '', _attention_source('stale_schedule'))
    sql = sql.replace('TIMESTAMPDIFF(HOUR, ', 'HOURS(')
    db = sqlite3.connect(':memory:')
    db.create_function('HOURS', 2, _hours)
    db.create_function('SUBSTRING_INDEX', 3, _substring_index)
    db.create_function('UTC_TIMESTAMP', 0, lambda: NOW)
    db.create_function('GREATEST', 2, max)
    db.create_function('CONCAT', -1, lambda *a: ''.join(map(str, a)))
    db.execute("ATTACH ':memory:' AS s")
    db.execute('CREATE TABLE s.task (id INTEGER PRIMARY KEY, template_id, status, params, environment, arguments, created, start)')
    db.execute('CREATE TABLE s.project__template (id, name)')
    db.execute('CREATE TABLE s.project__schedule (id, template_id, cron_format, active, repository_id)')
    db.execute('CREATE TABLE s.event (object_type, object_id, description, created)')
    db.execute('CREATE TABLE backups (hostname, backup_level, application, file_name, timestamp)')
    db.execute('CREATE TABLE v_removed_apps (hostname, backup_level, application)')
    db.execute('CREATE TABLE estate_hosts (hostname)')
    db.execute("INSERT INTO s.project__template VALUES (7, 'Job')")
    db.execute('INSERT INTO s.project__schedule VALUES (5, 7, ?, 1, ?)', [cron, 1 if cron == ON_COMMIT else None])
    db.execute("INSERT INTO s.task (template_id, status, created) VALUES (7, 'success', ?)", [last_run])
    db.executemany("INSERT INTO s.event VALUES ('schedule', ?, ?, ?)", events)
    # the first source of the UNION has no head of its own to cut, the last one ends with the view's closing part
    source = sql[sql.index('SELECT'):].rsplit('\n) a', 1)[0]
    assert [r[3] for r in db.execute(source)] == (['Job'] if listed else [])


def test_the_view_reads_only_what_the_logging_user_may():
    """Semaphore's database holds the key store, so the logging user has SELECT per table (2026-12-22). A new table
    here needs its GRANT on the live server first: without it the view is refused and the health run fails."""
    granted = {'task', 'project__template', 'project__schedule',
               'event'}   # event: only object_type, object_id, description and created
    sql = re.sub(r'(?m)^[ \t]*--[^\n]*$', '', (ROOT / 'templates/attention/attention.sql.j2').read_text())
    assert set(re.findall(r'\{\{ semaphore_db_name \}\}\.(\w+)', sql)) == granted


def _update(hosts, active=True, extra=''):
    return {'name': hosts, 'playbook': 'update_systems.yaml', 'arguments': '["-e hosts_variable=%s%s"]' % (hosts, extra),
            'schedule': [{'cron': '0 3 * * 3', 'active': active}]}


BY_HAND = 'No scheduled update reaches it (paused, or left out of the job): reboot it by hand.'


@pytest.mark.parametrize('templates, auto, text', [
    ([_update('ubuntu:debian')], True, 'The next update run reboots it.'),
    ([_update('ubuntu:debian', False)], True, BY_HAND),
    ([_update('ubuntu:debian', False), _update('proxmox')], True, BY_HAND),
    ([_update('ubuntu'), _update('proxmox', False)], True, 'The next update run reboots it.'),
    # the application update never reboots the host
    ([_update('ubuntu', False), _update('amp', True, ' -e update_scope=software')], True, BY_HAND),
    # an active job that leaves this host out
    ([_update('ubuntu', True, ' --limit ubuntu:localhost:!amp')], True, BY_HAND),
    ([_update('ubuntu', True, ' --limit ubuntu:localhost:!other')], True, 'The next update run reboots it.'),
    ([_update('ubuntu', False)], False, 'It never restarts by itself. Run its update job with Only this machine: dev and Restart: yes.'),
])
def test_reboot_row(templates, auto, text):
    rows = as_data(render(call_site(CHECK, 'host_health_issues', 'updates_paused'), {
        'host_health_issues': [], '_reboot_needed': True, '_reboot_reason': 'required by package updates',
        'update_auto_reboot': auto, 'inventory_hostname': 'dev.lan', 'group_names': ['amp', 'ubuntu'],
        '_registry': {'semaphore_templates': templates}}))
    assert rows[0]['detail'] == 'required by package updates. ' + text


def test_the_registry_names_the_hosts_of_every_os_update_job():
    """updates_paused reads them from `arguments`; a job written another way would be missed."""
    registry = yaml.safe_load((ROOT / 'vars/configs/semaphore_templates.yaml').read_text())['semaphore_templates']
    jobs = {t['name']: t['arguments'] for t in registry
            if t['playbook'] == 'update_systems.yaml' and 'hosts_variable=' in str(t.get('arguments'))}
    for group in ('ubuntu', 'debian', 'ledgr_runners', 'proxmox'):
        assert [n for n, a in jobs.items() if re.search(r'hosts_variable=([\w]+:)*%s\b' % group, a)], group

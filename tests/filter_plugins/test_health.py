"""filter_plugins/health.py: alert on change by item (maintain_health), unit tests and the real call sites.

health_alert_plan is new logic (no Jinja program to compare with). The call-site tests render the expressions the
check files use today (read from the YAML) with Ansible's own templar, on rows shaped exactly as the checks write
them, so a change to a check's detail format that breaks its item rule fails here.
"""

import health
import pytest
import yaml
from conftest import ROOT, as_data, call_site, render

CTRL = 'controller.lan'


def _row(check, status, detail, value='x'):
    return {'check_name': check, 'status': status, 'value': value, 'detail': detail}


def _prev(check, status, detail, host=CTRL, value='x'):
    return {'hostname': host, 'check_name': check, 'check_status': status, 'check_value': value,
            'check_detail': detail}


def _plan(row, previous, host=CTRL):
    return health.health_alert_plan([row], previous, host)[0]


# ── health_items: one case per item rule, in the format each check writes ──────

@pytest.mark.parametrize('check,detail,want', [
    ('appliance_reachable', 'pikvm.lan, udmp.lan', ['pikvm.lan', 'udmp.lan']),
    ('stale_backup', 'a.lan — 9d ago (2026-11-30 UTC) | b.lan — 4d ago (2026-12-05 UTC)', ['a.lan', 'b.lan']),
    ('schedule_coverage', 'Deploy — Docs [Site], Backup — Hosts [All]', ['Backup — Hosts [All]', 'Deploy — Docs [Site]']),
    ('unifi_device_health', 'AP Office, Switch 8', ['AP Office', 'Switch 8']),
    ('inventory_coverage', 'vm1: not in group ubuntu; vm2: in inventory group docker but has no entry',
     ['vm1: not in group ubuntu', 'vm2: in inventory group docker but has no entry']),
    ('beszel_monitoring',
     'Missing from hub: a, b; In hub, no definition: old (host1); Alerts to fix: 2; Hub has no Discord notification '
     'target; Down 26h: c; Old agent: d 0.12.1 (hub 0.13.0)',
     ['Alerts to fix: #1', 'Alerts to fix: #2', 'Down: c', 'Hub has no Discord notification target',
      'In hub, no definition: old (host1)', 'Missing from hub: a', 'Missing from hub: b', 'Old agent: d']),
    ('dozzle_agents', 'Missing from the hub: a, b; Container alert rules differ from the repo',
     ['Container alert rules differ from the repo', 'Missing from the hub: a', 'Missing from the hub: b']),
    # '; ' inside a finding's own list continues its label; parentheses keep "T1 (a, b)" whole; synced is skipped
    ('semaphore_templates',
     'Created outside IaC (not in the registry): X, Y; Differs from the registry: T1 (a, b); T2 (c); '
     'Registry problems: n1: bad; n2: worse; synced 2 description(s): P, Q',
     ['Created outside IaC (not in the registry): X', 'Created outside IaC (not in the registry): Y',
      'Differs from the registry: T1 (a, b)', 'Differs from the registry: T2 (c)', 'Registry problems: n1: bad',
      'Registry problems: n2: worse']),
    ('docker_health', '2 not running: web (missing), stack media (unreadable) | 1 unhealthy: db',
     ['not running: stack media', 'not running: web', 'unhealthy: db']),
    ('smart_health', 'sda sdb', ['sda', 'sdb']),
    ('zfs_pool', 'tank:DEGRADED pool2:FAULTED', ['pool2:FAULTED', 'tank:DEGRADED']),
    ('docker_http', 'radarr, sonarr', ['radarr', 'sonarr']),
    ('known_hosts', 'a.lan, a', ['a', 'a.lan']),
    ('ssl_cert', 'one.example 12d, two.example -3d', ['one.example', 'two.example']),
    # empty / missing detail
    ('docker_http', '', []),
    ('docker_http', None, []),
])
def test_health_items(check, detail, want):
    assert health.health_items(detail, check) == want


def test_health_items_no_rule():
    assert health.health_items('91.2% used', 'disk_space') is None


# ── health_alert_plan: the decisions ──────────────────────────────────────────

@pytest.mark.parametrize('row,previous,action,new', [
    # first run / lookup failed: everything that is not ok alerts (no "new" list: all of it is new)
    (_row('appliance_reachable', 'critical', 'a'), [], 'alert', []),
    (_row('appliance_reachable', 'critical', 'a'), None, 'alert', []),
    # ok was the last state (no open row): alert
    (_row('appliance_reachable', 'critical', 'a'), [_prev('stale_backup', 'warning', 'a')], 'alert', []),
    # same items: quiet
    (_row('appliance_reachable', 'critical', 'a, b'), [_prev('appliance_reachable', 'critical', 'b, a')], 'open', []),
    # a new item next to the old ones
    (_row('appliance_reachable', 'critical', 'a, b'), [_prev('appliance_reachable', 'critical', 'a')], 'alert', ['b']),
    # swapped: A recovered, B went down, still "1 unreachable" -> alert for B
    (_row('appliance_reachable', 'critical', 'b', '1 unreachable'),
     [_prev('appliance_reachable', 'critical', 'a', value='1 unreachable')], 'alert', ['b']),
    # an item removed (the rest unchanged): quiet (recovery is report_recoveries' job when the check is ok)
    (_row('appliance_reachable', 'critical', 'a'), [_prev('appliance_reachable', 'critical', 'a, b')], 'open', []),
    # status escalation with the same items: alert
    (_row('ssl_cert', 'critical', 'one 3d'), [_prev('ssl_cert', 'warning', 'one 12d')], 'alert', []),
    # status lowered, same items: quiet
    (_row('ssl_cert', 'warning', 'one 12d'), [_prev('ssl_cert', 'critical', 'one 3d')], 'open', []),
    # the age in an item is not its identity
    (_row('ssl_cert', 'warning', 'one 11d'), [_prev('ssl_cert', 'warning', 'one 12d')], 'open', []),
    # ok now: never an alert (recovery handled elsewhere)
    (_row('appliance_reachable', 'ok', ''), [_prev('appliance_reachable', 'critical', 'a')], 'ok', []),
    # numeric checks keep the status key
    (_row('disk_space', 'warning', '85.2% used'), [_prev('disk_space', 'warning', '84.9% used')], 'open', []),
    (_row('disk_space', 'critical', '95% used'), [_prev('disk_space', 'warning', '84.9% used')], 'alert', []),
    (_row('disk_space', 'warning', '85% used'), [_prev('disk_space', 'critical', '95% used')], 'alert', []),
    # a previous row without a detail (NULL): everything is new
    (_row('docker_http', 'critical', 'radarr'), [_prev('docker_http', 'critical', None)], 'alert', ['radarr']),
    # another host's state is not used
    (_row('appliance_reachable', 'critical', 'a'), [_prev('appliance_reachable', 'critical', 'a', host='x.lan')],
     'alert', []),
    # a previous ok row (not in the query, but if it were) does not count as open
    (_row('appliance_reachable', 'critical', 'a'), [_prev('appliance_reachable', 'ok', 'a')], 'alert', []),
    # count findings: more is new, fewer is not
    (_row('beszel_monitoring', 'check_warning', 'Alerts to fix: 3'),
     [_prev('beszel_monitoring', 'check_warning', 'Alerts to fix: 2')], 'alert', ['Alerts to fix: 3']),
    (_row('beszel_monitoring', 'check_warning', 'Alerts to fix: 1'),
     [_prev('beszel_monitoring', 'check_warning', 'Alerts to fix: 2')], 'open', []),
    # CHECK 34: a second drifting template adds no finding line but is a new item
    (_row('semaphore_templates', 'check_warning', 'Differs from the registry: T1 (a); T2 (b)', '1 finding(s)'),
     [_prev('semaphore_templates', 'check_warning', 'Differs from the registry: T1 (a)', value='1 finding(s)')],
     'alert', ['Differs from the registry: T2 (b)']),
    # docker: a second container under the same critical status
    (_row('docker_health', 'critical', '2 not running: web (missing), db (exited)'),
     [_prev('docker_health', 'critical', '1 not running: web (missing)')], 'alert', ['not running: db']),
    # docker: the same container changing state is not new
    (_row('docker_health', 'critical', '1 not running: web (exited)'),
     [_prev('docker_health', 'critical', '1 not running: web (missing)')], 'open', []),
])
def test_health_alert_plan(row, previous, action, new):
    p = _plan(row, previous)
    assert (p['action'], p['new_items']) == (action, new)
    assert {k: v for k, v in p.items() if k not in ('action', 'new_items')} == row


def test_health_alert_plan_keeps_order_and_host():
    rows = [_row('docker_http', 'critical', 'a, b'), _row('disk_space', 'ok', '10%'),
            _row('smart_health', 'critical', 'sda')]
    prev = [_prev('docker_http', 'critical', 'a', host='h1.lan'), _prev('smart_health', 'critical', 'sda',
                                                                         host='h1.lan')]
    plan = health.health_alert_plan(rows, prev, 'h1.lan')
    assert [(p['check_name'], p['action'], p['new_items']) for p in plan] == [
        ('docker_http', 'alert', ['b']), ('disk_space', 'ok', []), ('smart_health', 'open', [])]


# ── the real call sites ───────────────────────────────────────────────────────

PLAY1 = {
    'tasks/health/02_stale_backups.yaml': 'stale_backup',
    'tasks/health/08_appliance_reachability.yaml': 'appliance_reachable',
    'tasks/health/28_schedule_coverage.yaml': 'schedule_coverage',
    'tasks/health/29_unifi_device_health.yaml': 'unifi_device_health',
    'tasks/health/32_beszel_drift.yaml': 'beszel_monitoring',
    'tasks/health/33_dozzle_drift.yaml': 'dozzle_agents',
    'tasks/health/34_semaphore_templates.yaml': 'semaphore_templates',
    'tasks/health/36_inventory_coverage.yaml': 'inventory_coverage',
}


def _tasks(path):
    out = []

    def walk(tasks):
        for t in tasks:
            out.append(t)
            walk(t.get('block', []))
            walk(t.get('rescue', []))
    walk(yaml.safe_load((ROOT / path).read_text()))
    return out


@pytest.mark.parametrize('path,check', sorted(PLAY1.items()))
def test_play1_call_site(path, check):
    """Each Play 1 check records its row first, then decides on that row (the last one) with the controller."""
    tasks = _tasks(path)
    names = [t.get('name', '') for t in tasks]
    alert = next(i for i, t in enumerate(tasks) if t.get('ansible.builtin.include_tasks') == 'tasks/common/notify.yaml')
    record = next(i for i, n in enumerate(names) if n.startswith('Record ') and check in str(tasks[i]))
    assert record < alert, 'the row must be recorded before the alert decides on it'
    assert "_hc.action == 'alert'" in tasks[alert]['when']
    expr = call_site(path, '_hc', 'health_alert_plan')
    earlier = [_row('other', 'warning', 'z')]
    variables = {'controller_fqdn': CTRL,
                 'play1_health_results': earlier + [_row(check, 'critical', 'a, b')],
                 '_prev_health': [_prev(check, 'critical', 'a'), _prev(check, 'critical', 'b, c', host='x.lan')]}
    got = as_data(render(expr, variables))
    want = health.health_alert_plan([_row(check, 'critical', 'a, b')], variables['_prev_health'], CTRL)[0]
    assert got == want
    assert got['action'] == 'alert'
    # no state at all (first run, or setup_state failed before setting it): alert
    del variables['_prev_health']
    assert as_data(render(expr, variables))['action'] == 'alert'


def _host_alert_vars():
    task = next(t for t in _tasks('tasks/health/report_host_alerts.yaml') if t.get('name') == 'Send alert for hosts '
                'with issues')
    return task['vars']


def _render_host(issues, prev, beszel=()):
    v = _host_alert_vars()
    variables = {'item': 'h1.lan', 'hostvars': {'h1.lan': {'host_health_issues': issues}},
                 '_prev_health': prev, '_beszel_hosts': list(beszel),
                 'health_beszel_owned_checks': ['disk_space', 'memory']}
    new = as_data(render('{{ _new_issues }}', variables, {'_new_issues': v['_new_issues']}))
    fields = as_data(render(v['discord_fields'], variables, {'_new_issues': v['_new_issues']})) if new else []
    return new, fields


def test_host_alerts_call_site():
    issues = [_row('docker_health', 'critical', '2 not running: web (missing), db (exited)', 'web (missing), db '
                   '(exited) not running'),
              _row('disk_space', 'warning', '85% used', '85%'),
              _row('smart_health', 'critical', 'sda', '1 disk(s) failing'),
              _row('ntp_sync', 'ok', '', 'ok')]
    prev = [_prev('docker_health', 'critical', '1 not running: web (missing)', host='h1.lan'),
            _prev('disk_space', 'warning', '84% used', host='h1.lan'),
            _prev('smart_health', 'critical', 'sda', host='h1.lan')]
    new, fields = _render_host(issues, prev)
    assert [(i['check_name'], i['new_items']) for i in new] == [('docker_health', ['not running: db'])]
    assert fields[0]['value'].endswith(' — new: not running: db')

    # first run: every non-ok issue, no "new" suffix
    new, fields = _render_host(issues, [])
    assert [i['check_name'] for i in new] == ['docker_health', 'disk_space', 'smart_health']
    assert not any('— new:' in f['value'] for f in fields)

    # Beszel-owned metrics on a Beszel host are left to Beszel
    new, _ = _render_host(issues, [], beszel=['h1'])
    assert [i['check_name'] for i in new] == ['docker_health', 'smart_health']


def test_round_trip_play1_rows():
    """Runs against the rows the previous run wrote: swap A for B, then nothing new, then B and C."""
    path, check = 'tasks/health/08_appliance_reachability.yaml', 'appliance_reachable'
    expr = call_site(path, '_hc', 'health_alert_plan')

    def run(unreachable, prev):
        row = _row(check, 'critical' if unreachable else 'ok', ', '.join(unreachable),
                   '%d unreachable' % len(unreachable))
        plan = as_data(render(expr, {'controller_fqdn': CTRL, 'play1_health_results': [row], '_prev_health': prev}))
        stored = [_prev(check, row['status'], row['detail'], value=row['value'])] if unreachable else []
        return plan, stored

    p1, s1 = run(['pikvm'], [])
    assert p1['action'] == 'alert'
    p2, s2 = run(['udmp'], s1)                      # same count, different appliance
    assert (p2['action'], p2['new_items']) == ('alert', ['udmp'])
    p3, s3 = run(['udmp'], s2)
    assert p3['action'] == 'open'
    p4, _ = run(['udmp', 'unvr'], s3)
    assert (p4['action'], p4['new_items']) == ('alert', ['unvr'])

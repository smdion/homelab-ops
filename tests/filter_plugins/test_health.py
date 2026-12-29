"""filter_plugins/health.py: alert on change by item (maintain_health), unit tests and the real call sites.

health_alert_plan is new logic (no Jinja program to compare with). The call-site tests render the expressions the
check files use today (read from the YAML) with Ansible's own templar, on rows shaped exactly as the checks write
them, so a change to a check's detail format that breaks its item rule fails here.
"""

import json

import docker_health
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
    ('pbs_backup_age', 'core (400) — 40h old, limit 36h | dev (402) — no snapshot', ['core (400)', 'dev (402)']),
    ('schedule_coverage', 'Deploy — Docs [Site], Backup — Hosts [All]', ['Backup — Hosts [All]', 'Deploy — Docs [Site]']),
    # the registry-paused note is informational: never an item, with or without missing templates before it
    ('schedule_coverage', 'Deploy — Docs [Site]; paused (intentional): Update — AMP [Instances], Update — Ubuntu [OS]',
     ['Deploy — Docs [Site]']),
    ('schedule_coverage', 'paused (intentional): Update — AMP [Instances], Update — Ubuntu [OS]', []),
    ('unifi_device_health', 'AP Office, Switch 8', ['AP Office', 'Switch 8']),
    ('runner_dependencies', 'ansible.mysql: missing, pinned 5.2.1; PyMySQL (pip): 1.1.0, pinned 1.2.3',
     ['PyMySQL (pip): 1.1.0, pinned 1.2.3', 'ansible.mysql: missing, pinned 5.2.1']),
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
    # plan PR 21 object findings: each object is its own item
    ('semaphore_templates',
     'Objects in the registry, not live: view Setup; Objects differ: environment amp (json); inventory root (ssh_key); '
     'Objects created outside IaC: environment handmade, view Extra',
     ['Objects created outside IaC: environment handmade', 'Objects created outside IaC: view Extra',
      'Objects differ: environment amp (json)', 'Objects differ: inventory root (ssh_key)',
      'Objects in the registry, not live: view Setup']),
    ('docker_health', '2 not running: web (missing), stack media (unreadable) | 1 unhealthy: db',
     ['not running: stack media', 'not running: web', 'unhealthy: db']),
    ('smart_health', 'failing: sda sdb; unreadable: sdc; prefail: nvme0',
     ['failing: sda', 'failing: sdb', 'prefail: nvme0', 'unreadable: sdc']),
    ('smart_health', 'failing: sda[megaraid,0]', ['failing: sda[megaraid,0]']),
    # stored before PR 162: the failing disks only, unlabelled
    ('smart_health', 'sda sdb', ['failing: sda', 'failing: sdb']),
    ('smart_health', 'smartctl --scan exit 1: smartctl: cannot scan', ['smartctl --scan exit 1: smartctl: cannot scan']),
    ('smart_health', 'smart check task failed', ['smart check task failed']),
    ('zfs_pool', 'tank:DEGRADED pool2:FAULTED', ['pool2:FAULTED', 'tank:DEGRADED']),
    ('zfs_pool', 'rpool:FAULTED tank:DEGRADED data:ONLINE(errors)',
     ['data:ONLINE(errors)', 'rpool:FAULTED', 'tank:DEGRADED']),
    ('btrfs_health', '/data: 1 error counters; /: 3 error counters;', ['/', '/data']),
    ('btrfs_health', '/data: 1 error counters;', ['/data']),
    ('btrfs_health', 'device stats unreadable: / /data',
     ['device stats unreadable: /', 'device stats unreadable: /data']),
    ('oom_kills', '2 OOM kills — processes: java, node', ['java', 'node']),
    ('oom_kills', '1 OOM kills — process names unavailable', ['process names unavailable']),
    ('known_hosts', 'radarr, sonarr', ['radarr', 'sonarr']),
    ('known_hosts', 'a.lan, a', ['a', 'a.lan']),
    ('ssl_cert', 'one.example 12d, two.example -3d', ['one.example', 'two.example']),
    # CHECK 38: one item per gap / per crash record; parentheses keep "(watchdog-mux loads it at boot)" whole
    ('hardware_resilience',
     'watchdog: set WATCHDOG_MODULE=sp5100_tco; pstore: load efi_pstore; sysctl: kernel.panic=10',
     ['pstore: load efi_pstore', 'sysctl: kernel.panic=10', 'watchdog: set WATCHDOG_MODULE=sp5100_tco']),
    ('hardware_resilience', 'reboot pending: hardware watchdog sp5100_tco (watchdog-mux loads it at boot; once)',
     ['reboot pending: hardware watchdog sp5100_tco (watchdog-mux loads it at boot; once)']),
    ('crash_records', 'pstore: dmesg-efi_pstore-173375000001; archived: 173370000; watchdog reset: boot abc',
     ['archived: 173370000', 'pstore: dmesg-efi_pstore-173375000001', 'watchdog reset: boot abc']),
    # empty / missing detail
    ('known_hosts', '', []),
    ('known_hosts', None, []),
])
def test_health_items(check, detail, want):
    assert health.health_items(detail, check) == want


def test_health_items_no_rule():
    assert health.health_items('91.2% used', 'disk_space') is None
    assert health.health_items('6 journal errors since last check', 'journal_errors') is None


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
    (_row('known_hosts', 'critical', 'radarr'), [_prev('known_hosts', 'critical', None)], 'alert', ['radarr']),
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
    # SMART: a disk moving from prefail to failing is new (and worse); the same set is quiet
    (_row('smart_health', 'critical', 'failing: sda'), [_prev('smart_health', 'warning', 'prefail: sda')], 'alert',
     ['failing: sda']),
    (_row('smart_health', 'warning', 'unreadable: sdc; prefail: nvme0'),
     [_prev('smart_health', 'warning', 'unreadable: sdc; prefail: nvme0')], 'open', []),
    (_row('smart_health', 'warning', 'unreadable: sdc; prefail: nvme0'),
     [_prev('smart_health', 'warning', 'prefail: nvme0')], 'alert', ['unreadable: sdc']),
    # SMART row stored before PR 162 ("sda", failing): the same failing disk now is not new
    (_row('smart_health', 'critical', 'failing: sda'), [_prev('smart_health', 'critical', 'sda')], 'open', []),
    # ZFS: same pool, worse state is a new item
    (_row('zfs_pool', 'critical', 'tank:FAULTED'), [_prev('zfs_pool', 'critical', 'rpool:FAULTED tank:DEGRADED')],
     'alert', ['tank:FAULTED']),
    # OOM: a process not killed last run is new; the count is not
    (_row('oom_kills', 'critical', '3 OOM kills — processes: java'),
     [_prev('oom_kills', 'critical', '1 OOM kills — processes: java')], 'open', []),
    (_row('oom_kills', 'critical', '2 OOM kills — processes: java, node'),
     [_prev('oom_kills', 'critical', '1 OOM kills — processes: java')], 'alert', ['node']),
    # journal_errors keeps its status key
    (_row('journal_errors', 'warning', '9 journal errors since last check'),
     [_prev('journal_errors', 'warning', '6 journal errors since last check')], 'open', []),
    # docker: the same container changing state is not new
    (_row('docker_health', 'critical', '1 not running: web (exited)'),
     [_prev('docker_health', 'critical', '1 not running: web (missing)')], 'open', []),
])
def test_health_alert_plan(row, previous, action, new):
    p = _plan(row, previous)
    assert (p['action'], p['new_items']) == (action, new)
    assert {k: v for k, v in p.items() if k not in ('action', 'new_items')} == row


def test_health_alert_plan_keeps_order_and_host():
    rows = [_row('known_hosts', 'critical', 'a, b'), _row('disk_space', 'ok', '10%'),
            _row('smart_health', 'critical', 'sda')]
    prev = [_prev('known_hosts', 'critical', 'a', host='h1.lan'), _prev('smart_health', 'critical', 'sda',
                                                                         host='h1.lan')]
    plan = health.health_alert_plan(rows, prev, 'h1.lan')
    assert [(p['check_name'], p['action'], p['new_items']) for p in plan] == [
        ('known_hosts', 'alert', ['b']), ('disk_space', 'ok', []), ('smart_health', 'open', [])]


# ── the real call sites ───────────────────────────────────────────────────────

ALERT = 'tasks/health/alert_on_change.yaml'     # the shared ending
PLAY1 = {
    'tasks/health/02_stale_backups.yaml': 'stale_backup',
    'tasks/health/08_appliance_reachability.yaml': 'appliance_reachable',
    'tasks/health/28_schedule_coverage.yaml': 'schedule_coverage',
    'tasks/health/29_unifi_device_health.yaml': 'unifi_device_health',
    'tasks/health/32_beszel_drift.yaml': 'beszel_monitoring',
    'tasks/health/33_dozzle_drift.yaml': 'dozzle_agents',
    'tasks/health/34_semaphore_templates.yaml': 'semaphore_templates',
    'tasks/health/39_runner_dependencies.yaml': 'runner_dependencies',
    'tasks/health/23b_pbs_backup_age.yaml': 'pbs_backup_age',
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
    alert = next(i for i, t in enumerate(tasks) if t.get('ansible.builtin.include_tasks') == ALERT)
    record = next(i for i, n in enumerate(names) if n.startswith('Record ') and check in str(tasks[i]))
    assert record < alert, 'the row must be recorded before the alert decides on it'
    assert {'_alert_name', '_alert_operation', '_alert_detail', '_alert_field', '_alert_lines'} <= set(tasks[alert]['vars'])
    assert set(tasks[alert]['vars']) <= {'_alert_name', '_alert_operation', '_alert_detail', '_alert_field',
                                         '_alert_lines', '_alert_sep', '_alert_status'}
    expr = call_site(ALERT, '_hc', 'health_alert_plan')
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


def _shared_alert(row, lines, prev, **options):
    """What alert_on_change.yaml passes to notify.yaml for a check's inputs, or None when it sends nothing."""
    task = _tasks(ALERT)[0]
    texts = {k: v for k, v in task['vars'].items() if isinstance(v, str)}
    variables = {'controller_fqdn': CTRL, 'discord_color_warning': 'yellow', 'discord_color_failure': 'red',
                 'play1_health_results': [row], '_prev_health': prev, '_alert_name': 'Monitoring',
                 '_alert_operation': 'Drift', '_alert_detail': '2 finding(s)', '_alert_field': 'Findings',
                 '_alert_lines': lines, **options}
    if not all(render('{{ %s }}' % cond, variables, texts) for cond in task['when']):
        return None
    out = {k: render(v, variables, texts) for k, v in texts.items() if k.startswith('discord_')}
    return dict(out, value=render(task['vars']['discord_fields'][0]['value'], variables, texts))


def test_shared_alert_sends_only_what_is_new():
    row = _row('beszel_monitoring', 'check_warning', 'Missing from hub: a, b')
    first = _shared_alert(row, ['Missing from hub: a, b', 'x'], [])
    assert (first['discord_status'], first['discord_color']) == ('warning', 'yellow')
    assert first['discord_detail'] == '2 finding(s)' and first['value'] == 'Missing from hub: a, b\nx'
    known_a = [_prev('beszel_monitoring', 'check_warning', 'Missing from hub: a')]
    assert _shared_alert(row, ['l'], known_a)['discord_detail'] == '2 finding(s)\n**New**\n• Missing from hub: b'
    known_both = [_prev('beszel_monitoring', 'check_warning', 'Missing from hub: a, b')]
    assert _shared_alert(row, ['l'], known_both) is None
    failed = _shared_alert(row, ['p', 'q'], [], _alert_status='failed', _alert_sep=', ')
    assert (failed['discord_status'], failed['discord_color'], failed['value']) == ('failed', 'red', 'p, q')


def test_shared_alert_needs_lines():
    """CHECK 29: a warning row (firmware to upgrade) without a disconnected device sends nothing."""
    assert _shared_alert(_row('unifi_device_health', 'warning', 'AP Office'), [], []) is None


# ── the findings of the drift checks (32, 33, 34) ─────────────────────────────

def _beszel_result(**changes):
    counts = dict.fromkeys(('alert_creates', 'alert_updates', 'alert_deletes', 'monitor_creates', 'monitor_updates',
                            'monitor_extras'), 0)
    result = {'details': {'missing': [], 'changed': [], 'orphans': []}, 'counts': counts, 'webhook_missing': False,
              'health': {'down': [], 'outdated': []}}
    for key, value in changes.items():
        result[key] = {**result[key], **value} if isinstance(value, dict) else value
    return result


def test_beszel_findings():
    assert health.beszel_findings(_beszel_result()) == []
    assert health.beszel_findings(_beszel_result(
        details={'missing': ['a', 'b'], 'orphans': ['old (h)']}, counts={'alert_creates': 1, 'alert_deletes': 2,
                                                                        'monitor_extras': 1},
        webhook_missing=True, health={'down': [{'name': 'c', 'hours': 26}],
                                      'outdated': [{'name': 'd', 'version': '0.12.1', 'hub': '0.13.0'}]})) == [
        'Missing from hub: a, b', 'In hub, no definition: old (h)', 'Alerts to fix: 3',
        'Network monitors not in the definitions: 1', 'Hub has no Discord notification target', 'Down 26h: c',
        'Old agent: d 0.12.1 (hub 0.13.0)']


def test_semaphore_findings_use_the_labels_the_items_are_read_with():
    keys = [key for key, _ in health._SEMAPHORE_LISTS]
    findings = health.semaphore_findings({'details': {key: [key] for key in keys}})
    assert findings == ['%s: %s' % pair for pair in zip(health._SEMAPHORE_LABELS, keys, strict=True)]
    row = health.findings_health_row(findings, 'semaphore_templates')
    assert health.health_items(row['detail'], 'semaphore_templates') == sorted(findings)
    assert health.semaphore_findings({'details': dict.fromkeys(keys[:8], [])}) == []     # no objects_* lists


def test_findings_health_row():
    def values(*args):
        row = health.findings_health_row(*args)
        return row['status'], row['value'], row['detail']

    assert values([], 'dozzle_agents') == ('ok', 'in sync', '')
    assert values(['a', 'b'], 'dozzle_agents') == ('check_warning', '2 finding(s)', 'a; b')
    assert values([], 'semaphore_templates', ['P', 'Q']) == (
        'ok', 'synced 2 description(s)', 'synced 2 description(s): P, Q')
    assert values(['a'], 'semaphore_templates', ['P']) == (
        'check_warning', '1 finding(s)', 'a; synced 1 description(s): P')


def _host_alert_vars():
    task = next(t for t in _tasks('tasks/health/report_host_alerts.yaml') if t.get('name') == 'Send alert for hosts '
                'with issues')
    return task['vars']


def _render_host(issues, prev, beszel=(), owners=None, ctx=None):
    v = _host_alert_vars()
    variables = {'item': 'h1.lan', 'hostvars': {'h1.lan': {'host_health_issues': issues}},
                 '_prev_health': prev,
                 'health_alert_owners': owners if owners is not None else {'disk_space': 'beszel', 'memory': 'beszel'},
                 '_alert_owner_ctx': ctx if ctx is not None else {'beszel': list(beszel)}}
    new = as_data(render('{{ _new_issues }}', variables, {'_new_issues': v['_new_issues']}))
    fields = as_data(render(v['discord_fields'], variables, {'_new_issues': v['_new_issues']})) if new else []
    return new, fields


CRASHES = ['archived: 1798111644', 'unclean boot: ended 2026-12-24 11:27 UTC (boot c6e96f76f57f48f8bf65eeb88992ae5b)',
           'archived: 1798521240', 'watchdog reset: boot 13bbd43c-0bef-44cd-b0a7-6c1b4d6f2e24']


def test_alert_text_lists_what_is_new_and_counts_the_rest():
    """The defiance alert of 2026-12-28 was one paragraph of every record since November, the new ones twice."""
    row = _row('crash_records', 'critical', '; '.join(CRASHES), '4 crash record(s), 1 unclean boot(s); text in d/crash/x.txt')
    prev = [_prev('crash_records', 'critical', '; '.join(CRASHES[:2]))]
    issue = health.health_alert_plan([row], prev, prev[0]['hostname'])[0]
    assert health.health_alert_text(issue).split('\n') == [
        '4 crash record(s), 1 unclean boot(s)', 'text in d/crash/x.txt', '**New**',
        '• crash trace saved 2026-12-29 05:14 UTC', '• watchdog reset: boot 13bbd43c', '2 older, still open']
    # never open before: every item, none marked as new
    text = health.health_alert_text(health.health_alert_plan([row], [], 'h')[0]).split('\n')
    assert text[2:4] == ['• crash trace saved 2026-12-24 11:27 UTC', '• unclean boot: ended 2026-12-24 11:27 UTC (boot c6e96f76)']
    assert len(text) == 6


@pytest.mark.parametrize('value, detail, text', [
    ('97.6%', '97.6% used of 12867MB', '97.6% used of 12867MB'),
    ('pending', 'required by package updates', 'pending — required by package updates'),
    ('pending', '', 'pending'),
    ('2 gap(s)', 'a; b', '2 gap(s) — a; b'),
    ('12 gap(s)', '; '.join('gap number %d' % i for i in range(12)),
     '12 gap(s)\n' + '\n'.join('• gap number %d' % i for i in range(10)) + '\n… +2 more'),
])
def test_alert_text_of_a_check_that_was_not_open(value, detail, text):
    assert health.health_alert_text({'check_name': 'some_check', 'value': value, 'detail': detail}) == text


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
    assert fields[0]['value'].endswith('**New**\n• not running: db\n1 older, still open')

    # first run: every non-ok issue, nothing marked as new
    new, fields = _render_host(issues, [])
    assert [i['check_name'] for i in new] == ['docker_health', 'disk_space', 'smart_health']
    assert not any('**New**' in f['value'] for f in fields)

    # Beszel-owned metrics on a Beszel host are left to Beszel
    new, _ = _render_host(issues, [], beszel=['h1'])
    assert [i['check_name'] for i in new] == ['docker_health', 'smart_health']


# ── O4: one pager per signal (health_alert_owners) ────────────────────────────

OWNERS = yaml.safe_load((ROOT / 'group_vars/all/40_health.yaml').read_text())['health_alert_owners']


def _docker_row(stopped=(), unhealthy=()):
    """The docker_health row CHECK 14 writes, with its parts (filter_plugins/docker_health.py)."""
    return docker_health.docker_health_row(list(stopped), list(unhealthy))


def test_owner_map_has_the_owner_decisions():
    """health_alert_owners as planned (O4) and decided (D20, D21): every owner is one setup_state knows."""
    assert OWNERS['docker_health'] == {'unhealthy': 'beszel'}
    assert OWNERS['oom_kills'] == {'cgroup': 'dozzle'}                       # D21
    assert OWNERS['unraid_array'] == 'unraid' and OWNERS['smart_health'] == 'unraid'   # D20
    assert OWNERS['wan_connectivity'] == 'beszel_hub'
    assert OWNERS['appliance_reachable'] == 'beszel_hub'                     # O5
    known = {'beszel', 'dozzle', 'unraid', 'beszel_hub'}
    for owner in OWNERS.values():
        assert (set(owner.values()) if isinstance(owner, dict) else {owner}) <= known


def test_real_liberty_privoxy_row_is_beszels():
    """The real row of 2026-12-09 / 12-17 (liberty, Beszel agent): no page from health, still a row for Needs
    Attention (the caller logs every row; only the paged list loses it)."""
    row = _docker_row(unhealthy=['privoxy'])
    assert (row['value'], row['detail']) == ('privoxy unhealthy', '1 unhealthy: privoxy')   # the stored row, unchanged
    ctx = {'beszel': ['liberty'], 'unraid': ['liberty']}
    assert health.health_paged_issues([row], 'liberty.lan', OWNERS, ctx) == []
    # without a Beszel agent health still pages it
    assert health.health_paged_issues([row], 'nobeszel.lan', OWNERS, ctx) == [row]


def test_docker_health_keeps_not_running_for_health():
    row = _docker_row(stopped=['web'], unhealthy=['privoxy'])
    paged = health.health_paged_issues([row], 'liberty.lan', OWNERS, {'beszel': ['liberty']})
    assert len(paged) == 1
    assert (paged[0]['status'], paged[0]['value'], paged[0]['detail']) == (
        'critical', 'web not running', '1 not running: web')
    # the trimmed detail still reads as the same items, so alert on change works on it
    assert health.health_items(paged[0]['detail'], 'docker_health') == ['not running: web']


def test_oom_split_d21():
    parts = [{'part': 'system', 'status': 'critical', 'value': '1 kills', 'detail': '1 OOM kills — processes: java'},
             {'part': 'cgroup', 'status': 'critical', 'value': '1 kills', 'detail': '1 OOM kills — processes: node'}]
    row = {'check_name': 'oom_kills', 'status': 'critical', 'value': '2 kills',
           'detail': '2 OOM kills — processes: java, node', 'parts_sep': ', ', 'parts': parts}
    ctx = {'dozzle': ['core']}
    # Dozzle host: only the system kill pages from health
    paged = health.health_paged_issues([row], 'core.lan', OWNERS, ctx)
    assert [p['detail'] for p in paged] == ['1 OOM kills — processes: java']
    # cgroup kills only: nothing for health to send
    only_cg = dict(row, parts=[dict(parts[0], status='ok'), parts[1]])
    assert health.health_paged_issues([only_cg], 'core.lan', OWNERS, ctx) == []
    # PVE node (no Dozzle): health pages the whole row
    assert health.health_paged_issues([row], 'defiance.lan', OWNERS, ctx) == [row]


def test_unraid_native_owns_array_and_smart_d20():
    rows = [_row('unraid_array', 'critical', 'disk3 disabled'), _row('smart_health', 'critical', 'failing: sdb')]
    ctx = {'unraid': ['liberty']}
    assert health.health_paged_issues(rows, 'liberty.lan', OWNERS, ctx) == []
    assert [r['check_name'] for r in health.health_paged_issues(rows, 'defiance.lan', OWNERS, ctx)] == [
        'unraid_array', 'smart_health']
    assert health.health_owned_checks('liberty.lan', OWNERS, ctx) == ['smart_health', 'unraid_array']


def test_owned_checks_and_unknown_owner():
    ctx = {'beszel': ['h1'], 'beszel_hub': '*'}
    owned = health.health_owned_checks('h1.lan', OWNERS, ctx)
    assert {'disk_space', 'memory', 'cpu_load', 'wan_connectivity', 'appliance_reachable'} <= set(owned)
    assert 'docker_health' not in owned                       # owned only in part: recoveries still report it
    # an owner the context does not know never silences health
    assert health.health_paged_issues([_row('disk_space', 'warning', '85%')], 'h1.lan', {'disk_space': 'nobody'},
                                      ctx) == [_row('disk_space', 'warning', '85%')]
    # a dict owner on a row without parts: sent unchanged
    plain = _row('docker_health', 'critical', '1 unhealthy: x')
    assert health.health_paged_issues([plain], 'h1.lan', OWNERS, ctx) == [plain]


def test_host_alerts_call_site_owner_parts():
    """report_host_alerts.yaml with the real owner map: the not-running part alerts, the unhealthy part doesn't."""
    issues = [_docker_row(stopped=['web'], unhealthy=['privoxy'])]
    new, fields = _render_host(issues, [], owners=OWNERS, ctx={'beszel': ['h1']})
    assert [(i['check_name'], i['detail']) for i in new] == [('docker_health', '1 not running: web')]
    assert 'privoxy' not in fields[0]['value']


def test_recoveries_call_site_skips_owned():
    task = next(t for t in _tasks('tasks/health/report_recoveries.yaml')
                if t.get('name') == 'Find what recovered since the last run')
    expr = task['ansible.builtin.set_fact']['_recovered']
    variables = {'_prev_open': ['h1.lan|disk_space|warning', 'h1.lan|docker_health|critical',
                                'controller.lan|appliance_reachable|critical'],
                 '_all_results': [dict(_row('disk_space', 'ok', ''), hostname='h1.lan'),
                                  dict(_row('docker_health', 'ok', ''), hostname='h1.lan'),
                                  dict(_row('appliance_reachable', 'ok', ''), hostname='controller.lan')],
                 'health_alert_owners': OWNERS,
                 '_alert_owner_ctx': {'beszel': ['h1'], 'beszel_hub': '*'}}
    assert as_data(render(expr, variables)) == ['h1 · docker health']


def test_appliance_check_reads_beszel_monitors():
    """O5: CHECK 8's targets are the core tcp 443 monitors (defined once), and it doesn't page while owned."""
    beszel = yaml.safe_load((ROOT / 'group_vars/all/50_beszel.yaml').read_text())
    hc = yaml.safe_load((ROOT / 'group_vars/all/40_health.yaml').read_text())
    targets = as_data(render(hc['appliance_check_hosts'], {'beszel_network_monitors': beszel['beszel_network_monitors']}))
    # (the YAML strings stay unrendered here; Ansible renders vault_domain_local where they are used)
    assert targets == ['udmp.{{ vault_domain_local }}', 'unvr.{{ vault_domain_local }}',
                       'pikvm.{{ vault_domain_local }}']
    notify = next(t for t in _tasks('tasks/health/08_appliance_reachability.yaml')
                  if t.get('name') == 'Send alert for unreachable appliances')
    assert as_data(render('{{ ' + notify['when'] + ' }}', {'controller_fqdn': CTRL, 'health_alert_owners': OWNERS,
                                                    '_alert_owner_ctx': {'beszel_hub': '*'}})) is False


def test_round_trip_play1_rows():
    """Runs against the rows the previous run wrote: swap A for B, then nothing new, then B and C."""
    check = 'appliance_reachable'
    expr = call_site(ALERT, '_hc', 'health_alert_plan')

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


# ── Play 2 rows as the real check files build them (PR 162 formats) ───────────
# The set_fact tasks of a check's block run in order with Ansible's templar on a given probe output (the shell task
# itself is covered by tests/tasks/test_health_probes.py), so the detail parsed here is the one the check writes.

def _check_row(path, raw_name, stdout, rc=0, extra=None):
    variables = {'host_health_issues': [], 'health_oom_kills_max': 1, 'health_journal_errors_max': 5}
    variables.update(extra or {})
    variables[raw_name] = {'stdout': stdout, 'stdout_lines': stdout.splitlines(), 'rc': rc, 'stderr': ''}
    block = yaml.safe_load((ROOT / path).read_text())[0]['block']
    for task in block:
        facts = task.get('ansible.builtin.set_fact')
        if facts is None:
            continue
        templates = {k: v for k, v in (task.get('vars') or {}).items()}
        for k, v in facts.items():
            value = render(v, variables, templates) if isinstance(v, str) else v
            # a fact is plain data afterwards (strings stay strings, as set_fact stores them)
            variables[k] = value.strip() if isinstance(value, str) else json.loads(json.dumps(value))
    rows = variables['host_health_issues']
    assert len(rows) == 1
    return rows[0]


SMART_OUT = {
    'prefail': 'dev|sda|prefail|16\ndev|nvme0|ok|0\nend|2',
    'failing': 'dev|sda|failing|8\ndev|nvme0|ok|0\nend|2',
    'mixed': 'dev|sda|failing|8\ndev|sdb|failing|8\ndev|sdc|unreadable|2\ndev|nvme0|prefail|32\nend|4',
    'mixed_same': 'dev|nvme0|prefail|32\ndev|sdc|unreadable|2\ndev|sdb|failing|8\ndev|sda|failing|8\nend|4',
    'ok': 'dev|sda|ok|0\nend|1',
}


def _smart(name):
    return _check_row('tasks/health/15_smart_health.yaml', '_smart_raw', SMART_OUT[name])


def test_smart_rows_from_the_task_file():
    mixed = _smart('mixed')
    assert (mixed['status'], mixed['detail']) == ('critical', 'failing: sda sdb; unreadable: sdc; prefail: nvme0')
    assert health.health_items(mixed['detail'], 'smart_health') == [
        'failing: sda', 'failing: sdb', 'prefail: nvme0', 'unreadable: sdc']

    def plan(row, before):
        return _plan(row, [_prev('smart_health', before['status'], before['detail'])])

    prefail, failing = _smart('prefail'), _smart('failing')
    assert prefail['status'] == 'warning'
    assert (plan(failing, prefail)['action'], plan(failing, prefail)['new_items']) == ('alert', ['failing: sda'])
    assert plan(_smart('mixed_same'), mixed)['action'] == 'open'          # same set, other order
    assert _plan(mixed, [_prev('smart_health', 'critical', 'sda sdb')])['new_items'] == [   # pre-162 row
        'prefail: nvme0', 'unreadable: sdc']
    assert _smart('ok')['status'] == 'ok'


def _zfs(listing, xerr=()):
    out = ''.join('pool|%s|%s\n' % p for p in listing) + ''.join('xerr|%s\n' % x for x in xerr) + 'end'
    return _check_row('tasks/health/24_zfs_pool.yaml', '_zfs_pool_raw', out)


def test_zfs_rows_from_the_task_file():
    row = _zfs([('rpool', 'FAULTED'), ('tank', 'DEGRADED'), ('data', 'ONLINE'), ('ok', 'ONLINE')], xerr=['data'])
    assert (row['status'], row['detail']) == ('critical', 'rpool:FAULTED tank:DEGRADED data:ONLINE(errors)')
    assert health.health_items(row['detail'], 'zfs_pool') == ['data:ONLINE(errors)', 'rpool:FAULTED', 'tank:DEGRADED']
    # a pre-162 row of the same pools reads as the same items
    old = _prev('zfs_pool', 'critical', 'rpool:FAULTED tank:DEGRADED')
    assert _plan(_zfs([('rpool', 'FAULTED'), ('tank', 'DEGRADED')]), [old])['action'] == 'open'
    # the same pool getting worse is new
    worse = _plan(_zfs([('rpool', 'FAULTED'), ('tank', 'FAULTED')]), [old])
    assert (worse['action'], worse['new_items']) == ('alert', ['tank:FAULTED'])


def _btrfs(last, rc=0):
    return _check_row('tasks/health/25_btrfs_health.yaml', '_btrfs_raw', last, rc)


def test_btrfs_rows_from_the_task_file():
    one = _btrfs('errors|/data: 1 error counters; ')
    two = _btrfs('errors|/data: 4 error counters; /: 1 error counters; ')
    assert health.health_items(one['detail'], 'btrfs_health') == ['/data']
    assert health.health_items(two['detail'], 'btrfs_health') == ['/', '/data']
    p = _plan(two, [_prev('btrfs_health', one['status'], one['detail'])])
    assert (p['action'], p['new_items']) == ('alert', ['/'])
    unreadable = _btrfs('unreadable|/ /data ')
    assert health.health_items(unreadable['detail'], 'btrfs_health') == [
        'device stats unreadable: /', 'device stats unreadable: /data']


def _oom(procs):
    out = 'count|%d\n' % len(procs) + ''.join('proc|%s\n' % p for p in procs)
    return _check_row('tasks/health/13_oom_kills.yaml', '_oom_raw', out)


def test_oom_rows_from_the_task_file():
    java, both = _oom(['java']), _oom(['java', 'node'])
    assert both['detail'] == '2 OOM kills — processes: java, node'
    p = _plan(both, [_prev('oom_kills', java['status'], java['detail'])])
    assert (p['action'], p['new_items']) == ('alert', ['node'])
    again = _plan(_oom(['java', 'java']), [_prev('oom_kills', java['status'], java['detail'])])
    assert again['action'] == 'open'


# ── CHECK 28: registry-paused schedules (schedule_coverage_split) ─────────────

PAUSE = {'active': False, 'paused_reason': 'owner pause'}
REG = [
    {'name': 'Update — AMP [Instances]', 'schedule': [{'cron': '0 3 * * 6', 'name': 'Sat', **PAUSE}]},
    {'name': 'Backup — Hosts [All]', 'schedule': [{'cron': '0 1 * * 0', 'name': 'Sun'}]},
    {'name': 'Split — Half [Paused]', 'schedule': [{'cron': '0 1 * * 1', **PAUSE}, {'cron': '0 1 * * 2'}]},
    {'name': 'Manual — Run [Once]', 'playbook': 'x.yaml'},
]


def test_schedule_coverage_split_paused_vs_missing():
    uncovered = [{'name': n} for n in ('Update — AMP [Instances]', 'Backup — Hosts [All]', 'Split — Half [Paused]',
                                       'Manual — Run [Once]', 'Not — In [Registry]')]
    got = health.schedule_coverage_split(uncovered, REG)
    # only a template whose registry schedules are ALL paused is intentional
    assert [t['name'] for t in got['paused']] == ['Update — AMP [Instances]']
    # registry says active but live is off (switched off by hand): still missing, the warning stays
    assert [t['name'] for t in got['missing']] == ['Backup — Hosts [All]', 'Split — Half [Paused]',
                                                   'Manual — Run [Once]', 'Not — In [Registry]']
    assert health.schedule_coverage_split([], REG) == {'missing': [], 'paused': []}
    assert health.schedule_coverage_split(uncovered[:1], None)['missing'] == uncovered[:1]


def _check28_row(missing, paused):
    path = 'tasks/health/28_schedule_coverage.yaml'
    split = {'_missing_schedules': [{'name': n} for n in missing + paused], 'semaphore_templates': REG}
    got_paused = as_data(render(call_site(path, '_paused_schedules', 'schedule_coverage_split'), split))
    got_missing = as_data(render(call_site(path, '_missing_schedules', 'schedule_coverage_split'), split))
    expr = call_site(path, 'play1_health_results', "'schedule_coverage'")
    rows = as_data(render(expr, {'play1_health_results': [], '_missing_schedules': got_missing,
                                 '_paused_schedules': got_paused}))
    return rows[-1]


def test_check28_only_paused_is_ok_and_informational():
    row = _check28_row([], ['Update — AMP [Instances]'])
    assert (row['status'], row['value']) == ('ok', 'all covered (1 paused)')
    assert row['detail'] == 'paused (intentional): Update — AMP [Instances]'
    assert health.health_items(row['detail'], 'schedule_coverage') == []


def test_check28_missing_still_warns_alongside_paused():
    row = _check28_row(['Backup — Hosts [All]'], ['Update — AMP [Instances]'])
    assert (row['status'], row['value']) == ('warning', '1 missing')
    assert row['detail'] == 'Backup — Hosts [All]; paused (intentional): Update — AMP [Instances]'
    assert health.health_items(row['detail'], 'schedule_coverage') == ['Backup — Hosts [All]']


def test_check28_nothing_uncovered():
    row = _check28_row([], [])
    assert (row['status'], row['value'], row['detail']) == ('ok', 'all covered', '')

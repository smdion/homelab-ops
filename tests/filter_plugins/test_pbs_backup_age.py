"""filter_plugins/pbs_backup_age.py: the guests PBS backup jobs cover and the age of their newest snapshot (CHECK 23b).

New logic (no Jinja program to compare with). The inputs are shaped like the PVE API responses the check reads:
/cluster/backup, /storage (PBS ids), /cluster/resources?type=vm and /nodes/<n>/storage/<s>/content?content=backup.
"""

import pbs_backup_age as pba
import pytest
from health import health_items

NOW = 1_800_000_000
H = 3600


def guest(vmid, name, gtype='qemu', pool=None, node='n1', template=0):
    return {'vmid': vmid, 'name': name, 'type': gtype, 'pool': pool, 'node': node, 'template': template}


def snap(vmid, hours_ago, fmt='pbs-vm'):
    return {'vmid': vmid, 'ctime': NOW - hours_ago * H, 'format': fmt}


def endpoint(jobs, resources, content, storages=('pbs',), name='cluster'):
    return {'endpoint': name, 'jobs': jobs, 'storages': list(storages), 'resources': resources, 'content': content}


POOL_JOB = {'id': 'j1', 'enabled': 1, 'schedule': '01:00', 'storage': 'pbs', 'pool': 'production'}


def test_all_fresh_is_ok():
    ep = endpoint([POOL_JOB], [guest(400, 'core', pool='production'), guest(401, 'apps', pool='production')],
                  {'pbs': [snap(400, 10), snap(400, 34), snap(401, 2)]})
    plan = pba.pbs_backup_age_plan([ep], NOW, 36)
    assert plan['row'] == {'check_name': 'pbs_backup_age', 'status': 'ok', 'value': '2 guests ok', 'detail': ''}


def test_guest_without_snapshot_is_an_item():
    ep = endpoint([POOL_JOB], [guest(400, 'core', pool='production'), guest(402, 'dev', pool='production')],
                  {'pbs': [snap(400, 10)]})
    row = pba.pbs_backup_age_plan([ep], NOW, 36)['row']
    assert row['status'] == 'warning'
    assert row['value'] == '1 of 2 stale: newest backup missing or older than its job allows'
    assert row['detail'] == 'dev (402) — no snapshot'


def test_stale_snapshot_names_age_and_limit():
    ep = endpoint([POOL_JOB], [guest(400, 'core', pool='production')], {'pbs': [snap(400, 40)]})
    assert pba.pbs_backup_age_plan([ep], NOW, 36)['row']['detail'] == 'core (400) — 40h old, limit 36h'


def test_weekly_job_gets_a_week_of_slack():
    job = {'id': 'w', 'enabled': 1, 'schedule': 'sun 01:00', 'storage': 'pbs', 'vmid': '601'}
    ep = endpoint([job], [guest(601, 'bgw-syslog', gtype='lxc', node='sentinel')],
                  {'pbs': [snap(601, 100, fmt='pbs-ct')]}, name='sentinel')
    assert pba.pbs_backup_age_plan([ep], NOW, 36)['row']['status'] == 'ok'
    ep['content'] = {'pbs': [snap(601, 200, fmt='pbs-ct')]}
    assert pba.pbs_backup_age_plan([ep], NOW, 36)['row']['detail'] == 'bgw-syslog (601) — 8.3d old, limit 7.5d'


def test_strictest_job_wins_for_a_guest_in_two_jobs():
    weekly = {'id': 'w', 'enabled': 1, 'schedule': 'sun 01:00', 'storage': 'pbs', 'vmid': '400'}
    ep = endpoint([weekly, POOL_JOB], [guest(400, 'core', pool='production')], {'pbs': [snap(400, 50)]})
    assert pba.pbs_backup_age_plan([ep], NOW, 36)['row']['detail'] == 'core (400) — 50h old, limit 36h'


@pytest.mark.parametrize('job_extra, expected', [
    ({'all': 1}, ['a (1)', 'b (2)']),
    ({'all': 1, 'exclude': '2'}, ['a (1)']),
    ({'vmid': '2,99'}, ['b (2)']),                       # 99 does not exist: skipped
    ({'all': 1, 'node': 'n2'}, ['b (2)']),
])
def test_job_selection(job_extra, expected):
    job = dict({'id': 'j', 'enabled': 1, 'schedule': '01:00', 'storage': 'pbs'}, **job_extra)
    ep = endpoint([job], [guest(1, 'a'), guest(2, 'b', node='n2'), guest(9000, 'tmpl', template=1)], {'pbs': []})
    items = pba.pbs_backup_age_plan([ep], NOW, 36)['stale']
    assert [i.split(' — ')[0] for i in items] == expected


def test_disabled_and_non_pbs_jobs_and_parked_guests_are_skipped():
    jobs = [dict(POOL_JOB, enabled=0), dict(POOL_JOB, storage='local'),
            {'id': 'p', 'enabled': 1, 'schedule': '01:00', 'storage': 'pbs', 'vmid': '900'}]
    ep = endpoint(jobs, [guest(400, 'core', pool='production'), guest(900, 'sandbox')], {'pbs': []})
    plan = pba.pbs_backup_age_plan([ep], NOW, 36, parked_names=['sandbox.example'])
    assert plan['row']['value'] == '0 guests ok'


def test_snapshot_type_must_match_guest_type():
    ep = endpoint([POOL_JOB], [guest(400, 'core', pool='production')], {'pbs': [snap(400, 1, fmt='pbs-ct')]})
    assert pba.pbs_backup_age_plan([ep], NOW, 36)['row']['detail'] == 'core (400) — no snapshot'


def test_unreadable_endpoint_is_one_item_and_others_still_count():
    good = endpoint([POOL_JOB], [guest(400, 'core', pool='production')], {'pbs': [snap(400, 1)]})
    bad = {'endpoint': 'sentinel', 'error': 'API read failed (HTTP 401)'}
    row = pba.pbs_backup_age_plan([good, bad], NOW, 36)['row']
    assert row['status'] == 'warning'
    assert row['value'] == 'could not check sentinel'      # nothing is known to be stale
    assert row['detail'] == 'sentinel endpoint — API read failed (HTTP 401)'
    old = endpoint([POOL_JOB], [guest(400, 'core', pool='production')], {'pbs': [snap(400, 40)]})
    value = pba.pbs_backup_age_plan([old, bad], NOW, 36)['row']['value']
    assert value.startswith('1 of 1 stale') and value.endswith('; could not check sentinel')


@pytest.mark.parametrize('schedule, hours', [
    ('01:00', 36), ('*-*-* 01:00', 36), ('daily', 36), (None, 36), ('weekly', 180), ('monthly', 756),
    ('sun 01:00', 180), ('mon..fri 02:00', 84), ('sat,sun 03:00', 156), ('fri..mon 01:00', 108),
])
def test_schedule_limits(schedule, hours):
    assert pba.pve_schedule_max_hours(schedule, 36) == hours


def test_items_are_stable_for_alert_on_change():
    """The health item rule keeps "<name> (<vmid>)": a guest whose age grows is the same item, not a new alert."""
    first = 'core (400) — 40h old, limit 36h | dev (402) — no snapshot'
    later = 'core (400) — 64h old, limit 36h | dev (402) — no snapshot'
    assert health_items(first, 'pbs_backup_age') == health_items(later, 'pbs_backup_age') == ['core (400)', 'dev (402)']

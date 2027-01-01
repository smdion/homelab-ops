"""tasks/health/ceph_health.yaml: what one node's `ceph health` line becomes, muted warnings included.

The old key type of every Ceph key was muted by hand, so nothing showed it until the owner asked (2027-01-01).
"""

import pytest
import yaml
from conftest import ROOT, as_data, render

TASKS = yaml.safe_load((ROOT / 'tasks/health/ceph_health.yaml').read_text())[0]['block']
MUTED = '(muted: AUTH_INSECURE_KEYS_ALLOWED AUTH_INSECURE_SERVICE_KEY_TYPE)'


def _row(line, host='a'):
    values = {'_ceph_raw': {'stdout': line}, 'host_health_issues': [], 'inventory_hostname': host,
              'groups': {'pve': ['off', 'a', 'b'], 'parked': ['off']}}
    for task in TASKS:
        for name, text in task.get('ansible.builtin.set_fact', {}).items():
            values[name] = render(text, values)
    row, = as_data(values['host_health_issues'])
    return row['status'], row['value'], row['detail']


@pytest.mark.parametrize('line, host, want', [
    ('HEALTH_OK', 'a', ('ok', 'HEALTH_OK', '')),
    ('HEALTH_OK ' + MUTED, 'a', ('warning', '2 muted', 'Healthy, but muted by hand: AUTH_INSECURE_KEYS_ALLOWED, AUTH_INSECURE_SERVICE_KEY_TYPE')),
    ('HEALTH_OK (muted: OSD_DOWN(4m))', 'a', ('warning', '1 muted', 'Healthy, but muted by hand: OSD_DOWN(4m)')),
    ('CEPH_NOT_INSTALLED', 'a', ('ok', 'not configured', '')),
])
def test_healthy(line, host, want):
    assert _row(line, host) == want


def test_one_node_reports_the_muted_warnings():
    assert [_row('HEALTH_OK ' + MUTED, host)[0] for host in ('a', 'b')] == ['warning', 'ok']


@pytest.mark.parametrize('line, status', [('HEALTH_WARN 1 osds down ' + MUTED, 'warning'), ('HEALTH_ERR full', 'critical'),
                                          ('CEPH_ERROR', 'critical')])
@pytest.mark.parametrize('host', ['a', 'b'])
def test_a_real_problem_keeps_its_own_text(line, status, host):
    got = _row(line, host)
    assert got[0] == status and got[2] == line

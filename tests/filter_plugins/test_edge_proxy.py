"""filter_plugins/edge_proxy.py: the NPM objects report (synthetic rows only; no real domains)."""

import copy
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
from edge_proxy import npm_fingerprint, npm_report  # noqa: E402

NOW = datetime(2026, 12, 26, tzinfo=timezone.utc).timestamp()
HOSTS = [
    {'id': 1, 'domain_names': ['*.example.invalid'], 'forward_scheme': 'https', 'forward_host': '10.0.0.50',
     'forward_port': 8081, 'ssl_forced': True, 'certificate_id': 9, 'created_on': '2025-01-01 00:00:00',
     'modified_on': '2026-12-01 00:00:00', 'owner_user_id': 1, 'meta': {'nginx_online': True}},
    {'id': 2, 'domain_names': ['example.invalid'], 'forward_scheme': 'https', 'forward_host': '10.0.0.50',
     'forward_port': 8081, 'ssl_forced': True, 'certificate_id': 10, 'meta': {}},
]
CERTS = [{'id': 9, 'provider': 'letsencrypt', 'expires_on': '2027-02-23 21:09:17'},
         {'id': 10, 'provider': 'letsencrypt', 'expires_on': '2027-01-05 00:00:00'}]


def live():
    return copy.deepcopy({'proxy-hosts': HOSTS, 'certificates': CERTS, 'redirection-hosts': [], 'streams': [],
                          'dead-hosts': [], 'access-lists': []})


def desired(**over):
    d = {'proxy_hosts': npm_fingerprint('proxy-hosts', HOSTS),
         'expected_counts': {'redirection-hosts': 0, 'streams': 0, 'dead-hosts': 0, 'access-lists': 0},
         'cert_warn_days': 7}
    d.update(over)
    return d


def test_in_sync():
    report = npm_report(desired(), live(), NOW)
    assert report['findings'] == []
    assert report['certificates'] == [{'id': 10, 'days_left': 10}, {'id': 9, 'days_left': 59}]


def test_runtime_state_and_order_are_not_drift():
    state = live()
    state['proxy-hosts'] = list(reversed(state['proxy-hosts']))
    state['proxy-hosts'][0]['meta'] = {'nginx_online': False, 'letsencrypt_agree': True}
    state['proxy-hosts'][0]['modified_on'] = '2026-12-26 10:00:00'
    assert npm_report(desired(), state, NOW)['in_sync']


def test_changed_host_reports_the_new_fingerprint():
    state = live()
    state['proxy-hosts'][1]['ssl_forced'] = False
    report = npm_report(desired(), state, NOW)
    assert len(report['findings']) == 1
    assert report['proxy_hosts']['sha256'] in report['findings'][0]


def test_new_redirection_host_is_drift():
    state = live()
    state['redirection-hosts'] = [{'id': 1}]
    assert npm_report(desired(), state, NOW)['findings'] == ['redirection-hosts: 1 in NPM (want 0)']


def test_certificate_close_to_expiry_warns():
    report = npm_report(desired(cert_warn_days=21), live(), NOW)
    assert report['findings'] == ['certificate 10 (letsencrypt): expires in 10 day(s) (warn below 21)']


def test_config_records_today():
    cfg = yaml.safe_load((ROOT / 'vars' / 'configs' / 'apps' / 'edge_proxy.yaml').read_text())['edge_proxy_npm']
    assert cfg['proxy_hosts']['count'] == 6 and len(cfg['proxy_hosts']['sha256']) == 64
    assert set(cfg['expected_counts']) == {'redirection-hosts', 'streams', 'dead-hosts', 'access-lists'}

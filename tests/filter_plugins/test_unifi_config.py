"""filter_plugins/unifi_network.py part b: port forwards and the fingerprinted sections (synthetic rows only)."""

import copy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
from unifi_network import unifi_config_report, unifi_fingerprint  # noqa: E402

POLICIES = [
    {'_id': 'a1', 'name': 'Allow Server to Test', 'action': 'ALLOW', 'enabled': True, 'index': 10000,
     'source': {'zone_id': 'z1'}, 'destination': {'zone_id': 'z2'}, 'predefined': False},
    {'_id': 'a2', 'name': 'Block All', 'action': 'BLOCK', 'enabled': True, 'index': 20000, 'predefined': True},
]
GROUPS = {'data': [
    {'_id': 'g1', 'name': 'Port - HTTPS', 'group_type': 'port-group', 'group_members': ['443'], 'site_id': 's'},
    {'_id': 'g2', 'name': 'Port - PIA Forwarded', 'group_type': 'port-group', 'group_members': ['51234']},
]}
FORWARDS = {'data': [{'_id': 'p1', 'name': 'Valheim', 'enabled': True, 'proto': 'tcp_udp', 'dst_port': '2456-2467',
                      'fwd': '10.0.0.70', 'fwd_port': '2456-2467', 'src': 'any'}]}
DNS = [{'_id': 'd1', 'key': 'host.example.invalid', 'record_type': 'A', 'value': '10.0.0.5', 'enabled': True}]
ROUTES = [{'_id': 'r1', 'description': 'Route', 'enabled': True, 'matching_target': 'IP', 'network_id': 'n1'}]


def live():
    return copy.deepcopy({'firewall_policies': POLICIES, 'firewall_groups': GROUPS, 'port_forwards': FORWARDS,
                          'static_dns': DNS, 'traffic_routes': ROUTES})


def desired():
    state = live()
    return {
        'port_forwards': {'Valheim': {'enabled': True, 'proto': 'tcp_udp', 'dst_port': '2456-2467',
                                      'fwd': '10.0.0.70', 'fwd_port': '2456-2467'}},
        'fingerprints': {k: unifi_fingerprint(k, state[k]) for k in
                         ('firewall_policies', 'firewall_groups', 'static_dns', 'traffic_routes')},
    }


def test_recorded_state_is_in_sync():
    report = unifi_config_report(desired(), live())
    assert report['findings'] == []
    assert report['fingerprints']['firewall_policies']['count'] == 1  # predefined policies are left out


def test_ids_and_order_do_not_matter():
    state = live()
    state['firewall_policies'] = [dict(p, _id='other') for p in reversed(POLICIES)]
    state['static_dns'] = [dict(DNS[0], _id='zzz')]
    assert unifi_config_report(desired(), state)['in_sync']


def test_the_order_of_a_list_in_a_policy_does_not_matter():
    """2027-01-01: one policy came back with the same devices in another order."""
    def policy(*macs):
        return [dict(POLICIES[0], source={'zone_id': 'z1', 'client_macs': list(macs)})]

    first = unifi_fingerprint('firewall_policies', policy('aa', 'bb'))
    assert unifi_fingerprint('firewall_policies', policy('bb', 'aa')) == first
    assert unifi_fingerprint('firewall_policies', policy('aa', 'cc')) != first


def test_policy_hit_counters_are_not_drift():
    """Task 31775: after a controller restart the policies carry hits / last_hit, which move with traffic."""
    state = live()
    state['firewall_policies'][0].update(hits=1234, last_hit=1798250000)
    assert unifi_config_report(desired(), state)['in_sync']


def test_pia_port_group_rewrite_is_not_drift():
    state = live()
    state['firewall_groups']['data'][1]['group_members'] = ['60000']
    assert unifi_config_report(desired(), state)['in_sync']


def test_changed_policy_is_reported_with_the_new_fingerprint():
    state = live()
    state['firewall_policies'][0]['enabled'] = False
    report = unifi_config_report(desired(), state)
    assert len(report['findings']) == 1
    finding = report['findings'][0]
    assert finding.startswith('firewall_policies: changed in UniFi (count 1, want 1; record sha256 ')
    assert report['fingerprints']['firewall_policies']['sha256'] in finding


def test_added_dns_record_changes_the_count():
    state = live()
    state['static_dns'].append({'key': 'new.example.invalid', 'record_type': 'A', 'value': '10.0.0.6'})
    assert 'static_dns: changed in UniFi (count 2, want 1' in unifi_config_report(desired(), state)['findings'][0]


def test_port_forward_drift_missing_and_extra():
    state = live()
    state['port_forwards']['data'][0]['fwd'] = '10.0.0.71'
    state['port_forwards']['data'].append({'name': 'Rust', 'enabled': False})
    assert unifi_config_report(desired(), state)['findings'] == [
        'port forward Valheim fwd: 10.0.0.71 (want 10.0.0.70)',
        'port forward Rust: in UniFi but not in network_definitions.unifi_config',
    ]
    state['port_forwards']['data'] = []
    assert unifi_config_report(desired(), state)['findings'] == ['port forward Valheim: missing in UniFi']


def test_the_gateway_log_target():
    """An address change of the log server went unnoticed for months (2026-12-28): the old one is reported now."""
    want = dict(desired(), system_log={'enabled': True, 'ip': '10.0.0.18', 'port': 514})
    setting = {'key': 'rsyslogd', 'enabled': True, 'ip': '10.0.0.18', 'port': '514', 'netconsole_enabled': False}
    assert unifi_config_report(want, dict(live(), system_log={'data': [setting]}))['in_sync']
    moved = dict(setting, ip='10.0.0.10', enabled=False)
    assert unifi_config_report(want, dict(live(), system_log={'data': [moved]}))['findings'] == [
        'system log enabled: False (want True)', 'system log ip: 10.0.0.10 (want 10.0.0.18)']
    assert 'system log ip: None (want 10.0.0.18)' in unifi_config_report(want, live())['findings']


def test_definitions_record_every_section():
    import yaml
    cfg = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'network_definitions.yaml').read_text())[
        'network_definitions']['unifi_config']
    assert set(cfg['fingerprints']) == {'firewall_policies', 'firewall_groups', 'static_dns', 'traffic_routes'}
    assert all(len(v['sha256']) == 64 for v in cfg['fingerprints'].values())
    assert set(cfg['port_forwards']) == {'Enshrouded', 'Windrose', 'Valheim'}

"""filter_plugins/unifi_network.py against the live networkconf shape (fields as read 2026-12-25; no keys or WAN data)."""

import copy
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
from unifi_network import unifi_network_report  # noqa: E402

NETWORKS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'network_definitions.yaml').read_text())[
    'network_definitions']['networks']
# The test network takes its VLAN and gateway from the vault until the restore/DR review; render them here.
NETWORKS['test'] = dict(NETWORKS['test'], vlan=1683, subnet='192.168.13.1/24')


def corp(name, vlan, subnet, start=None, stop=None, purpose='corporate', dhcp=True):
    n = {'name': name, 'purpose': purpose, 'ip_subnet': subnet, 'enabled': True, 'dhcpd_enabled': dhcp}
    if vlan is not None:
        n['vlan'] = vlan
    if start:
        n.update(dhcpd_start=start, dhcpd_stop=stop)
    return n


LIVE = {'data': [
    corp('Management (Untagged)', None, '10.10.0.1/24', '10.10.0.100', '10.10.0.254'),
    corp('homedwellers_ceph', 2, '10.10.2.1/24', '10.10.2.6', '10.10.2.254', dhcp=False),
    corp('homedwellers_server', 10, '10.10.10.1/24', '10.10.10.200', '10.10.10.249'),
    corp('homedwellers_video', 11, '10.10.11.1/24', '10.10.11.100', '10.10.11.254'),
    corp('homedwellers_private', 12, '10.10.12.1/24', '10.10.12.100', '10.10.12.254'),
    corp('homedwellers_iot', 13, '10.10.13.1/24', '10.10.13.100', '10.10.13.254'),
    corp('homedwellers_guest', 1680, '192.168.10.1/24', '192.168.10.6', '192.168.10.254'),
    corp('homedwellers_hosted', 1682, '192.168.12.1/24', '192.168.12.6', '192.168.12.254'),
    corp('homedwellers_test', 1683, '192.168.13.1/24', '192.168.13.6', '192.168.13.254'),
    corp('homedwellers_vpn', 1681, '192.168.11.1/24', '192.168.11.100', '192.168.11.200', purpose='guest'),
    {'name': 'L2TP Server', 'purpose': 'remote-user-vpn', 'ip_subnet': '192.168.3.1/24', 'enabled': True},
    {'name': 'RackNerd - ATL', 'purpose': 'vpn-client', 'ip_subnet': '10.253.100.4/32', 'enabled': True},
    {'name': 'PIAVPN - LAS', 'purpose': 'vpn-client', 'ip_subnet': '10.163.15.28/32', 'enabled': True},
    {'name': 'PIAVPN - SWE', 'purpose': 'vpn-client', 'ip_subnet': '10.69.6.81/32', 'enabled': True},
    {'name': 'AT&T WAN', 'purpose': 'wan', 'enabled': True},
    {'name': 'Internet 2', 'purpose': 'wan', 'enabled': True},
]}


def live():
    return copy.deepcopy(LIVE)


def find(state, name):
    return next(n for n in state['data'] if n['name'] == name)


def test_live_controller_is_in_sync():
    report = unifi_network_report(NETWORKS, LIVE)
    assert report['findings'] == []
    assert report['counts'] == {'defined': 16, 'live': 16}


def test_json_text_is_accepted():
    assert unifi_network_report(NETWORKS, json.dumps(LIVE))['in_sync']


def test_pia_address_rotation_is_not_drift():
    state = live()
    find(state, 'PIAVPN - LAS')['ip_subnet'] = '10.1.2.3/32'
    assert unifi_network_report(NETWORKS, state)['in_sync']


def test_changed_vlan_subnet_and_dhcp_are_drift():
    state = live()
    find(state, 'homedwellers_iot').update(vlan=14, ip_subnet='10.10.14.1/24', dhcpd_stop='10.10.13.200')
    assert unifi_network_report(NETWORKS, state)['findings'] == [
        'network iot (homedwellers_iot) vlan: 14 (want 13)',
        'network iot (homedwellers_iot) subnet: 10.10.14.1/24 (want 10.10.13.1/24)',
        'network iot (homedwellers_iot) dhcp range: 10.10.13.100-10.10.13.200 (want 10.10.13.100-10.10.13.254)',
    ]


def test_dhcp_turned_on_where_it_must_be_off():
    state = live()
    find(state, 'homedwellers_ceph')['dhcpd_enabled'] = True
    assert unifi_network_report(NETWORKS, state)['findings'] == ['network ceph (homedwellers_ceph) dhcp: on (want off)']


def test_untagged_stays_untagged():
    state = live()
    find(state, 'Management (Untagged)')['vlan'] = 0
    assert unifi_network_report(NETWORKS, state)['in_sync']


def test_new_and_missing_networks():
    state = live()
    state['data'] = [n for n in state['data'] if n['name'] != 'homedwellers_guest']
    state['data'].append(corp('homedwellers_cams', 1690, '192.168.20.1/24', '192.168.20.6', '192.168.20.254'))
    assert unifi_network_report(NETWORKS, state)['findings'] == [
        'network guest (homedwellers_guest): missing in UniFi',
        'network homedwellers_cams (corporate, vlan 1690): in UniFi but not in network_definitions.networks',
    ]


def test_disabled_network_is_drift():
    state = live()
    find(state, 'PIAVPN - SWE')['enabled'] = False
    assert unifi_network_report(NETWORKS, state)['findings'] == [
        'network pia_swe (PIAVPN - SWE) enabled: False (want True)']

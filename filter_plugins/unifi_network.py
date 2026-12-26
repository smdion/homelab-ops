"""UniFi networks: network_definitions.networks against the controller's networkconf (plan Phase 3 PR 18, D7: report).

Used by tasks/network/unifi_network_report.yaml (maintain_unifi.yaml Play 2). Unit-tested in
tests/filter_plugins/test_unifi_network.py. Nothing is ever written to UniFi.

Live shape: GET /proxy/network/api/s/default/rest/networkconf -> {"data": [{name, purpose, vlan, ip_subnet, enabled,
dhcpd_enabled, dhcpd_start, dhcpd_stop, ...}]}

Rules: a network is matched by unifi_name. Every defined network is checked for purpose and enabled (default true).
corporate / guest / remote-user-vpn networks also compare vlan (null = untagged), subnet and, when `dhcp` is given,
the DHCP server (false = off, {start, stop} = on with that range). vpn-client and wan networks are checked by name,
purpose and enabled only (tunnel addresses rotate; no public addresses in the repo). A live network that is not
defined is drift too.

Usage (Ansible):
    {{ network_definitions.networks | unifi_network_report(networkconf_json) }}
    -> {in_sync, findings, counts: {defined, live}}
"""

import json
from collections.abc import Mapping

ADDRESSED = ('corporate', 'guest', 'remote-user-vpn')


def _data(value):
    if isinstance(value, str):
        value = json.loads(value) if value.strip() else {}
    if isinstance(value, Mapping):
        value = value.get('data', [])
    return [v for v in (value or []) if isinstance(v, Mapping)]


def _s(value):
    return '' if value is None else str(value)


def _vlan(value):
    """UniFi omits vlan (or sends '' / 0) for an untagged network."""
    return '' if value in (None, '', 0, '0') else str(value)


def unifi_network_report(desired, networkconf):
    desired = desired if isinstance(desired, Mapping) else {}
    live = {n.get('name'): n for n in _data(networkconf)}
    findings = []
    for key, want in desired.items():
        if not isinstance(want, Mapping):
            continue
        name = want.get('unifi_name', key)
        have = live.get(name)
        label = 'network %s (%s)' % (key, name)
        if have is None:
            findings.append('%s: missing in UniFi' % label)
            continue
        if _s(want.get('purpose')) != _s(have.get('purpose')):
            findings.append('%s purpose: %s (want %s)' % (label, have.get('purpose'), want.get('purpose')))
        if bool(want.get('enabled', True)) != bool(have.get('enabled', True)):
            findings.append('%s enabled: %s (want %s)' % (label, have.get('enabled', True), want.get('enabled', True)))
        if want.get('purpose') not in ADDRESSED:
            continue
        if 'vlan' in want and _vlan(want.get('vlan')) != _vlan(have.get('vlan')):
            findings.append('%s vlan: %s (want %s)' % (label, _vlan(have.get('vlan')) or 'untagged',
                                                     _vlan(want.get('vlan')) or 'untagged'))
        if 'subnet' in want and _s(want.get('subnet')) != _s(have.get('ip_subnet')):
            findings.append('%s subnet: %s (want %s)' % (label, have.get('ip_subnet'), want.get('subnet')))
        if 'dhcp' in want:
            dhcp = want.get('dhcp')
            on = bool(have.get('dhcpd_enabled'))
            if dhcp is False:
                if on:
                    findings.append('%s dhcp: on (want off)' % label)
            elif isinstance(dhcp, Mapping):
                if not on:
                    findings.append('%s dhcp: off (want %s-%s)' % (label, dhcp.get('start'), dhcp.get('stop')))
                elif (_s(dhcp.get('start')), _s(dhcp.get('stop'))) != (_s(have.get('dhcpd_start')),
                                                                       _s(have.get('dhcpd_stop'))):
                    findings.append('%s dhcp range: %s-%s (want %s-%s)' % (
                        label, have.get('dhcpd_start'), have.get('dhcpd_stop'), dhcp.get('start'), dhcp.get('stop')))
    defined_names = {(w.get('unifi_name', k) if isinstance(w, Mapping) else k) for k, w in desired.items()}
    for name in sorted(set(live) - defined_names):
        findings.append('network %s (%s, vlan %s): in UniFi but not in network_definitions.networks' % (
            name, live[name].get('purpose'), _vlan(live[name].get('vlan')) or 'untagged'))
    return {'in_sync': not findings, 'findings': findings,
            'counts': {'defined': len(desired), 'live': len(live)}}


class FilterModule:
    def filters(self):
        return {'unifi_network_report': unifi_network_report}

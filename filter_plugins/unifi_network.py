"""UniFi networks: network_definitions.networks against the controller's networkconf (plan Phase 3 PR 18, D7: report).

Used by tasks/network/unifi_network_report.yaml (maintain_restart.yaml). Unit-tested in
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


# ── Part b: firewall, port forwards, static DNS, traffic routes (report only) ─────────────────────────────────────
# Port forwards are written out (no secrets, private targets). The other sections hold domains, a public address and
# site names that must not be in this public repo, so they are recorded as a count plus a SHA-256 of their normalized
# content: the report says THAT a section changed (and the new fingerprint to record), the UniFi UI shows what.
# Normalization drops ids and orders entries and the lists in them, so a re-save or a reorder in the API output is not
# drift. The members of the firewall group `Port - PIA Forwarded` are left out: pia_port_forward.py rewrites them.
VOLATILE_GROUP_MEMBERS = ('Port - PIA Forwarded',)
PORT_FORWARD_KEYS = ('enabled', 'proto', 'dst_port', 'fwd', 'fwd_port', 'src')


# Ids, plus live statistics: the firewall policies carry hit counters (hits, last_hit) that move with traffic and
# appear after a controller restart (found by the first drift run, task 31775). They are not configuration.
NOT_CONFIG_KEYS = ('_id', 'site_id', 'id', 'hits', 'last_hit')


def _strip_ids(value):
    if isinstance(value, Mapping):
        return {k: _strip_ids(v) for k, v in value.items() if k not in NOT_CONFIG_KEYS}
    if isinstance(value, list):
        # UniFi returns the same list in another order at times (the devices of a policy, 2027-01-01)
        return sorted((_strip_ids(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    return value


def _rows(value):
    if isinstance(value, str):
        value = json.loads(value) if value.strip() else []
    if isinstance(value, Mapping):
        value = value.get('data', [])
    return [v for v in (value or []) if isinstance(v, Mapping)]


def _normalized(section, rows):
    rows = _rows(rows)
    if section == 'firewall_policies':
        rows = [r for r in rows if not r.get('predefined')]
    if section == 'firewall_groups':
        rows = [dict(r, group_members=[] if r.get('name') in VOLATILE_GROUP_MEMBERS
                     else sorted(str(m) for m in r.get('group_members') or [])) for r in rows]
    rows = [_strip_ids(r) for r in rows]
    return sorted(rows, key=lambda r: json.dumps(r, sort_keys=True))


def unifi_fingerprint(section, rows):
    """{count, sha256} of one section's normalized content (also used to record a new fingerprint)."""
    import hashlib
    rows = _normalized(section, rows)
    return {'count': len(rows),
            'sha256': hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()}


def unifi_config_report(desired, live):
    """desired = network_definitions.unifi_config; live = {firewall_policies, firewall_groups, port_forwards,
    static_dns, traffic_routes, system_log}, each the API answer (list, {data: [...]} or JSON text)."""
    desired = desired if isinstance(desired, Mapping) else {}
    findings, fingerprints = [], {}
    for section, want in (desired.get('fingerprints') or {}).items():
        have = unifi_fingerprint(section, (live or {}).get(section))
        fingerprints[section] = have
        if int(want.get('count', -1)) != have['count'] or str(want.get('sha256')) != have['sha256']:
            findings.append('%s: changed in UniFi (count %s, want %s; record sha256 %s after checking it in the UI)'
                            % (section, have['count'], want.get('count'), have['sha256']))
    want_pf = desired.get('port_forwards') or {}
    have_pf = {r.get('name'): r for r in _rows((live or {}).get('port_forwards'))}
    for name, want in want_pf.items():
        have = have_pf.get(name)
        if have is None:
            findings.append('port forward %s: missing in UniFi' % name)
            continue
        for key in PORT_FORWARD_KEYS:
            if key in want and _s(want[key]).lower() != _s(have.get(key)).lower():
                findings.append('port forward %s %s: %s (want %s)' % (name, key, have.get(key), want[key]))
    for name in sorted(set(have_pf) - set(want_pf)):
        findings.append('port forward %s: in UniFi but not in network_definitions.unifi_config' % name)
    have_log = (_rows((live or {}).get('system_log')) or [{}])[0]
    for key, want in (desired.get('system_log') or {}).items():
        if _s(want).lower() != _s(have_log.get(key)).lower():
            findings.append('system log %s: %s (want %s)' % (key, have_log.get(key), want))
    return {'in_sync': not findings, 'findings': findings, 'fingerprints': fingerprints}


class FilterModule:
    def filters(self):
        return {'unifi_network_report': unifi_network_report,
                'unifi_config_report': unifi_config_report}

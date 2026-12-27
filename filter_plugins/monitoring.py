"""Monitoring filters: inventory coverage of the definitions and the desired Beszel systems.

Each filter replaces an inline Jinja program (named in its docstring) and returns
exactly what that program returned. tests/filter_plugins/ renders the original
Jinja next to each filter on the same inputs and asserts equal results.

Pure Python with no Ansible imports. The helpers copy the Jinja/Ansible semantics
the programs relied on (``bool`` / ``int`` coercion, Jinja's case-insensitive
``unique``, ``x | default(y, true)`` = ``x or y``).

Usage (Ansible):
    {{ vm_definitions | inventory_coverage(host_definitions, groups, _ic_names, _ic_reverse_groups) }}
    {{ vm_definitions | beszel_desired(host_definitions, groups['on_demand'] | default([]), ...) | to_json }}
    {{ beszel_network_monitors | beszel_host_probes(_beszel_desired | from_json, 'core') }}
"""

import re
from collections.abc import Mapping

_BOOL_TRUE = ('on', '1', 'true', 'yes')


def _to_bool(value):
    """Ansible's ``bool`` filter: yes/on/1/true (any case) and True/1 are true, everything else false."""
    if isinstance(value, str):
        value = value.lower()
    elif isinstance(value, int):
        value = str(value).lower()
    try:
        return value in _BOOL_TRUE or value == 1
    except TypeError:
        return False


def _to_int(value):
    """Jinja's ``int`` filter: int(), else int(float()), else 0."""
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return 0


def _unique(items):
    """Jinja's ``unique``: first occurrence kept, strings compared case-insensitively."""
    seen, out = [], []
    for item in items:
        key = item.lower() if isinstance(item, str) else item
        if key not in seen:
            seen.append(key)
            out.append(item)
    return out


def _attr(obj, key, default):
    """``obj.key | default(default)``: the default when obj is not a mapping or lacks the key."""
    return obj[key] if isinstance(obj, Mapping) and key in obj else default


def _short(host):
    """``host | regex_replace('[.].*$', '')``: the inventory short name."""
    return re.sub('[.].*$', '', host)


def _host_short(key, d):
    """``(d.vm_hostname | default(key, true) | string).split('.')[0]``."""
    return str(d.get('vm_hostname') or key).split('.')[0]


# ── tasks/monitoring/inventory_coverage.yaml ────────────────────────────────────

DEFAULT_REVERSE_GROUPS = ['ubuntu', 'ledgr_runners', 'docker_stacks', 'debian']


def _coverage_findings(name, d, groups, inv_short):
    out = []
    on_demand = [_short(h) for h in groups.get('on_demand', [])]
    # on_demand (started for updates) and parked (left alone) exclude each other
    if _to_bool(d.get('parked', False)) and ('on_demand' in d.get('inventory_groups', []) or name in on_demand):
        out.append(name + ': both parked and on_demand (pick one: on_demand = started for its updates, '
                   'parked = left alone)')
    has_groups, has_unmanaged = 'inventory_groups' in d, 'unmanaged' in d
    if has_groups and has_unmanaged:
        out.append(name + ': has both inventory_groups and unmanaged (pick one)')
    elif not has_groups and not has_unmanaged:
        out.append(name + ': no inventory_groups and no unmanaged reason in vm_definitions')
    elif has_unmanaged:
        if len(str(d['unmanaged']).strip()) == 0:
            out.append(name + ': unmanaged needs a reason')
        elif name in inv_short:
            out.append('%s: marked unmanaged (%s) but it is in the inventory' % (name, d['unmanaged']))
    elif isinstance(d['inventory_groups'], str) or len(d['inventory_groups']) == 0:
        out.append(name + ': inventory_groups must be a non-empty list')
    else:
        for g in d['inventory_groups']:
            if g not in groups:
                out.append('%s: inventory group %s does not exist' % (name, g))
            elif name not in [_short(h) for h in groups[g]]:
                out.append('%s: not in inventory group %s' % (name, g))
    return out


def inventory_coverage(vm_definitions, host_definitions, groups, names=None, reverse_groups=None):
    """Does every VM definition say where it lives in the inventory, and is it there?

    Replaces the program in tasks/monitoring/inventory_coverage.yaml (rules in that file's header).

    vm_definitions   -- every mapping entry with a vm_id is checked, matched on its key
    host_definitions -- entries with inventory_groups are checked, matched on their vm_hostname short name
    groups           -- the inventory's ``groups`` ({group: [hostname]})
    names            -- _ic_names: check only these definition keys; empty = all, plus the reverse check
    reverse_groups   -- _ic_reverse_groups: OS-managed groups whose hosts must all have a definition

    Returns {'findings': [str] (unique, in check order), 'checked': number of definitions checked}.
    """
    names = names or []
    reverse_groups = DEFAULT_REVERSE_GROUPS if reverse_groups is None else reverse_groups
    host_definitions = host_definitions or {}
    inv_short = [_short(h) for h in groups['all']]
    entries = [(name, name, d) for name, d in vm_definitions.items() if isinstance(d, Mapping) and 'vm_id' in d]
    entries += [(key, _host_short(key, d), d) for key, d in host_definitions.items()
                if isinstance(d, Mapping) and 'inventory_groups' in d]
    out, checked = [], 0
    for key, name, d in entries:
        if names and key not in names:
            continue
        checked += 1
        out += _coverage_findings(name, d, groups, inv_short)
    # Reverse (full check only): a host in an OS-managed group with no definition at all
    if not names:
        known = (list(vm_definitions.keys()) + list(host_definitions.keys())
                 + [_short(str(d['vm_hostname'])) for d in host_definitions.values()
                    if isinstance(d, Mapping) and 'vm_hostname' in d])
        for g in reverse_groups:
            if g not in groups:
                continue
            for h in groups[g]:
                if _short(h) not in known:
                    out.append('%s: in inventory group %s but has no vm_definitions or host_definitions entry'
                               % (_short(h), g))
    return {'findings': _unique(out), 'checked': checked}


# ── tasks/monitoring/beszel_desired.yaml ────────────────────────────────────────

DEFAULT_MONITOR_LOSS = {'value': 5, 'min': 0}


def _beszel_alerts(d, off_ok, alert_defaults):
    overrides = d['beszel'].get('alerts', {})
    alerts = {}
    for aname, aspec in alert_defaults.items():
        over = overrides.get(aname, None)
        if off_ok and aname == 'Status':
            alerts[aname] = False
        elif over is None:
            alerts[aname] = aspec
        elif over is False:
            alerts[aname] = False
        else:
            alerts[aname] = {'value': over, 'min': aspec['min']}
    return alerts


def beszel_desired(vm_definitions, host_definitions, on_demand_hosts, alert_defaults, network_monitors,
                   agent_port, monitor_interval=60, monitor_loss=None):
    """The desired Beszel systems (replaces the program in tasks/monitoring/beszel_desired.yaml).

    Every vm_definitions / host_definitions mapping whose ``beszel.agent`` is set and not 'none'.

    on_demand_hosts  -- groups['on_demand']: these hosts count as parked (off on purpose)
    alert_defaults   -- beszel_alert_defaults {name: {value, min}}; beszel.alerts overrides per definition
                        (number = new threshold, false = remove)
    network_monitors -- beszel_network_monitors {definition key: [{protocol, target, port, interval}]}
    agent_port, monitor_interval, monitor_loss -- beszel_agent_port, beszel_network_monitor_interval (60),
                        beszel_network_monitor_loss ({value: 5, min: 0})

    Returns [{key, short, name, address, port, alerts, parked, monitors}] in definition order
    (vm_definitions first). Callers render it with ``| to_json``.
    """
    monitor_loss = DEFAULT_MONITOR_LOSS if monitor_loss is None else monitor_loss
    od_short = [_short(h) for h in on_demand_hosts]
    out = []
    for src in (vm_definitions, host_definitions):
        for key, d in src.items():
            if not isinstance(d, Mapping) or _attr(d.get('beszel', {}), 'agent', 'none') == 'none':
                continue
            bz = d['beszel']
            proxy = d.get('proxy', [])
            proxy = [proxy] if isinstance(proxy, Mapping) else proxy
            upstreams = [p['upstream_ip'] for p in proxy if isinstance(p, Mapping) and 'upstream_ip' in p]
            upstream = (upstreams[0] if upstreams else '') or ''
            parked = d['parked'] if 'parked' in d else bz.get('parked', False)
            off_ok = _to_bool(parked) or _host_short(key, d) in od_short
            alerts = _beszel_alerts(d, off_ok, alert_defaults)
            monitors = [{'protocol': m['protocol'], 'target': m['target'], 'port': _to_int(m.get('port', 0)),
                         'interval': _to_int(m.get('interval', monitor_interval))}
                        for m in network_monitors.get(key, [])]
            if monitors and bz.get('alerts', {}).get('NetworkMonitorLoss', None) is not False:
                alerts['NetworkMonitorLoss'] = monitor_loss
            out.append({
                'key': key,
                'short': _host_short(key, d),
                'name': bz.get('name') or (_attr(d.get('guacamole', {}), 'name', None) or key),
                'address': bz.get('address') or str(d.get('vm_ip') or '') or upstream,
                'port': agent_port,
                'alerts': alerts,
                'parked': off_ok,
                'monitors': monitors,
            })
    return out


def beszel_host_probes(network_monitors, desired, host_key):
    """The network monitors a planned outage of one host breaks: [{address, protocol, target, port}].

    network_monitors -- beszel_network_monitors; ``hosts`` of a monitor lists the definition keys it depends on
    desired          -- the beszel_desired list; gives the address of the system that runs each probe
    """
    address = {s['key']: s['address'] for s in desired}
    return [{'address': address[prober], 'protocol': m['protocol'], 'target': m['target'],
             'port': _to_int(m.get('port', 0))}
            for prober, monitors in (network_monitors or {}).items() if prober in address
            for m in monitors if host_key in m.get('hosts', [])]


class FilterModule(object):
    def filters(self):
        return {
            'beszel_host_probes': beszel_host_probes,
            'inventory_coverage': inventory_coverage,
            'beszel_desired': beszel_desired,
        }

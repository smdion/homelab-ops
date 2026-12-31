"""Monitoring filters: the desired Beszel systems and the probes a planned outage breaks.

Pure Python with no Ansible imports. The helpers copy the Jinja/Ansible semantics
the inline programs before them relied on (``bool`` / ``int`` coercion,
``x | default(y, true)`` = ``x or y``).

Usage (Ansible):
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


def _attr(obj, key, default):
    """``obj.key | default(default)``: the default when obj is not a mapping or lacks the key."""
    return obj[key] if isinstance(obj, Mapping) and key in obj else default


def _short(host):
    """``host | regex_replace('[.].*$', '')``: the inventory short name."""
    return re.sub('[.].*$', '', host)


def _host_short(key, d):
    """``(d.vm_hostname | default(key, true) | string).split('.')[0]``."""
    return str(d.get('vm_hostname') or key).split('.')[0]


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
            'beszel_desired': beszel_desired,
        }

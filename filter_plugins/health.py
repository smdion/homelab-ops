"""maintain_health filters: alert on change by the affected ITEMS, not by a count or a status.

New logic (unit-tested in tests/filter_plugins/test_health.py), not a port of an older Jinja program.

A health check writes one row per host and check per run (health_checks: check_status, check_value, check_detail).
Alert on change used to compare "<host>|<check>|<status>" (Play 2) or "<host>|<check>|<value>" (Play 1, where the
value is a count such as "1 unreachable"), so a different appliance, container or disk failing under the same count
or status was never sent. Here the items (hosts, containers, disks, templates, findings) are read from the detail
text each check already writes, with the same parser for this run and the previous one, so the stored rows and
Needs Attention stay exactly as they were:

  alert  the check is not ok, and it was not open last run, or its status is worse (warning -> critical), or the
         detail names an item the previous run's detail did not (new_items lists them)
  open   not ok, open last run, nothing new: Needs Attention has it, Discord stays quiet
  ok     the check is ok (recoveries are reported by tasks/health/report_recoveries.yaml as before)

A check without an item rule (numeric drift such as disk %, memory, load) keeps the status key: it alerts when its
status was not open last run.

Usage (Ansible):
    {{ [row] | health_alert_plan(_prev_health, controller_fqdn) | first }}
    {{ issues | health_alert_plan(_prev_health, inventory_hostname) | selectattr('action', 'equalto', 'alert') }}
"""

import re
from collections.abc import Mapping

# Status order: a higher rank is worse. Unknown non-ok statuses rank as a warning.
_RANK = {'ok': 0, 'check_warning': 1, 'warning': 1, 'critical': 2}

# The top-level findings of CHECK 34 (tasks/health/34_semaphore_templates.yaml). Some of them join their own list
# with '; ' (the same separator as the findings), so a segment that starts with none of these labels belongs to the
# label before it.
_SEMAPHORE_LABELS = (
    'Created outside IaC (not in the registry)', 'In the registry, not live', 'Differs from the registry',
    'Schedules missing live', 'Schedules differ', 'Schedules created outside IaC', 'Duplicate live names',
    'Registry problems',
)

# How to read the items of a check from its check_detail. Keys:
#   mode      list      every part of the detail split on sep is an item
#             findings  every part is a finding "<label>: <a>, <b>" -> items "<label>: <a>", "<label>: <b>";
#                       "<label>: <N>" (a count, the only identity there is) -> "<label>: #1" .. "#N", so a higher
#                       count is new and a lower one is not; a part without a label is one item
#   sep       the separator the check joins its parts with
#   seg_subs  (pattern, replacement) applied to each part first (drop counts and ages that change every run)
#   item_subs (pattern, replacement) applied to each item
#   labels    findings with a fixed label set: a part that starts with none of them continues the label before it
#   skip      parts that start with this are not findings
# Splitting ignores separators inside (...) and [...], so "T1 (a, b)" stays one item.
ITEM_RULES = {
    # ── Play 1 (hostname = the controller) ──
    'stale_backup': {'mode': 'list', 'sep': ' | ', 'item_subs': [(r' — .*$', '')]},   # "host — 5d ago (...)"
    'appliance_reachable': {'mode': 'list', 'sep': ', '},
    'schedule_coverage': {'mode': 'list', 'sep': ', '},
    'unifi_device_health': {'mode': 'list', 'sep': ', '},
    'beszel_monitoring': {'mode': 'findings', 'sep': '; ',
                          'seg_subs': [(r'^Down \d+h: ', 'Down: ')],
                          'item_subs': [(r'^(Old agent: \S+) .*$', r'\1')]},
    'dozzle_agents': {'mode': 'findings', 'sep': '; '},
    'semaphore_templates': {'mode': 'findings', 'sep': '; ', 'labels': _SEMAPHORE_LABELS, 'skip': 'synced '},
    'inventory_coverage': {'mode': 'list', 'sep': '; '},
    # ── Play 2 (per host) ──
    # "2 not running: a (missing), b (exited) | 1 unhealthy: c" -> "not running: a", "not running: b", "unhealthy: c"
    'docker_health': {'mode': 'findings', 'sep': ' | ', 'seg_subs': [(r'^\d+ ', '')],
                      'item_subs': [(r' \([^()]*\)$', '')]},
    'smart_health': {'mode': 'list', 'sep': ' '},             # "sda sdb"
    'zfs_pool': {'mode': 'list', 'sep': ' '},                 # "tank:DEGRADED pool2:FAULTED"
    'docker_http': {'mode': 'list', 'sep': ', '},
    'known_hosts': {'mode': 'list', 'sep': ', '},
    'ssl_cert': {'mode': 'list', 'sep': ', ', 'item_subs': [(r' -?\d+d$', '')]},   # "name 12d" -> "name"
}

_LABEL_RE = re.compile(r'^([^:()\[\]]+): (.+)$', re.S)
_COUNT_RE = re.compile(r'^(.*): #\d+$')


def _split_top(text, sep):
    """Split on sep, except inside (...) or [...]. Parts are stripped; empty parts dropped."""
    if sep == ' ':
        return text.split()
    parts, depth, start, i = [], 0, 0, 0
    while i < len(text):
        ch = text[i]
        if ch in '([':
            depth += 1
        elif ch in ')]':
            depth = max(depth - 1, 0)
        elif depth == 0 and text.startswith(sep, i):
            parts.append(text[start:i])
            i += len(sep)
            start = i
            continue
        i += 1
    parts.append(text[start:])
    return [p.strip() for p in parts if p.strip()]


def _subs(text, rules):
    for pattern, repl in rules or ():
        text = re.sub(pattern, repl, text)
    return text.strip()


def health_items(detail, check_name):
    """The items a check's detail names, as a sorted list, or None when the check has no item rule."""
    rule = ITEM_RULES.get(check_name)
    if rule is None:
        return None
    text = '' if detail is None else str(detail)
    items = []
    if rule['mode'] == 'list':
        items = [_subs(p, rule.get('item_subs')) for p in _split_top(text, rule['sep'])]
    else:
        labels = rule.get('labels')
        current = None
        for seg in _split_top(text, rule['sep']):
            if rule.get('skip') and seg.startswith(rule['skip']):
                continue
            seg = _subs(seg, rule.get('seg_subs'))
            if labels is not None:
                label = next((lb for lb in labels if seg.startswith(lb + ': ')), None)
                if label is not None:
                    current, rest = label, seg[len(label) + 2:]
                elif current is not None:
                    rest = seg
                else:
                    items.append(seg)
                    continue
                parts = [rest] if label is None else _split_top(rest, ', ')
                items += [_subs('%s: %s' % (current, p), rule.get('item_subs')) for p in parts]
                continue
            m = _LABEL_RE.match(seg)
            if not m:
                items.append(_subs(seg, rule.get('item_subs')))
                continue
            label, rest = m.group(1).strip(), m.group(2).strip()
            if rest.isdigit():
                items += ['%s: #%d' % (label, k) for k in range(1, int(rest) + 1)]
            else:
                items += [_subs('%s: %s' % (label, p), rule.get('item_subs')) for p in _split_top(rest, ', ')]
    return sorted({i for i in items if i})


def _rank(status):
    return _RANK.get(str(status), 1)


def _readable(new, items):
    """new_items for the alert text: a count finding ("<label>: #k") is shown once as "<label>: <count now>"."""
    out, seen = [], set()
    for i in new:
        m = _COUNT_RE.match(i)
        if not m:
            out.append(i)
        elif m.group(1) not in seen:
            seen.add(m.group(1))
            out.append('%s: %d' % (m.group(1), sum(1 for x in items if _COUNT_RE.match(x)
                                                     and _COUNT_RE.match(x).group(1) == m.group(1))))
    return out


def health_alert_plan(current, previous, hostname):
    """Which of a host's check results to send to Discord.

    current  -- this run's results for one host: [{check_name, status, value, detail}] (host_health_issues or a
                Play 1 row)
    previous -- the previous run's non-ok rows of every host (setup_state.yaml _prev_health):
                [{hostname, check_name, check_status, check_value, check_detail}]; [] = no previous run, or the
                lookup failed: everything that is not ok alerts
    hostname -- the host these results are for (the hostname their rows are written with)

    Returns each current result plus action (alert | open | ok) and new_items (the items new since the last run;
    [] when the check has no item rule or was not open then, i.e. everything in it is new).
    """
    prev = {}
    for r in previous or []:
        if isinstance(r, Mapping) and str(r.get('hostname')) == str(hostname) and r.get('check_status') != 'ok':
            prev[r.get('check_name')] = r
    out = []
    for c in current:
        status = c.get('status')
        new = []
        if status == 'ok':
            action = 'ok'
        else:
            p = prev.get(c.get('check_name'))
            items = health_items(c.get('detail'), c.get('check_name'))
            if p is None:
                action = 'alert'
            elif items is None:
                action = 'open' if str(p.get('check_status')) == str(status) else 'alert'
            else:
                before = set(health_items(p.get('check_detail'), c.get('check_name')))
                new = [i for i in items if i not in before]
                worse = _rank(status) > _rank(p.get('check_status'))
                action = 'alert' if (new or worse) else 'open'
                new = _readable(new, items)
        out.append(dict(c, action=action, new_items=new))
    return out


class FilterModule(object):
    def filters(self):
        return {
            'health_items': health_items,
            'health_alert_plan': health_alert_plan,
        }

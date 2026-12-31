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

Also here: the one rule "a failure is cleared by a later success of the same job" (unsuperseded_failures) and the
health row built from it (failures_health_row), used by CHECK 1 (Semaphore runs, per template) and CHECK 4
(maintenance runs, per application + hostname + type + subtype). It is the rule Needs Attention's failed_run source
(latest run per template) and the run history clean-up's "superseded" purge (maintain_run_history.yaml) already apply.

And the drift checks 32, 33 and 34: beszel_findings, dozzle_findings and semaphore_findings turn what each sync
reports into one line per kind of difference, and findings_health_row makes the row from those lines.

Usage (Ansible):
    {{ [row] | health_alert_plan(_prev_health, controller_fqdn) | first }}
    {{ issues | health_alert_plan(_prev_health, inventory_hostname) | selectattr('action', 'equalto', 'alert') }}
    {{ planned_issue | health_alert_text }}
    {{ failures | unsuperseded_failures(successes, ['template_id'], 'id') }}
    {{ failures | failures_health_row(open_failures, 'semaphore_tasks', 'tpl_alias', 'critical') }}
"""

import re
from collections.abc import Mapping
from datetime import datetime, timezone

# Status order: a higher rank is worse. Unknown non-ok statuses rank as a warning.
_RANK = {'ok': 0, 'check_warning': 1, 'warning': 1, 'critical': 2}

# The top-level findings of CHECK 34 (tasks/health/34_semaphore_templates.yaml). Some of them join their own list
# with '; ' (the same separator as the findings), so a segment that starts with none of these labels belongs to the
# label before it.
_SEMAPHORE_LABELS = (
    'Created outside IaC (not in the registry)', 'In the registry, not live', 'Differs from the registry',
    'Schedules missing live', 'Schedules differ', 'Schedules created outside IaC', 'Duplicate live names',
    'Registry problems',
    # plan PR 21: views, inventories, environments, keys and the repository
    'Objects in the registry, not live', 'Objects differ', 'Objects created outside IaC',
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
#   (mode)    labelled  every part is "<label>: <a> <b>" with a label from `labels`, its list split on `inner`;
#                       a part without a ':' is an older detail that had no labels: its list gets `legacy_label`
#                       (not the rescue text "... task failed"); any other part (a probe error) is one item
# Splitting ignores separators inside (...) and [...], so "T1 (a, b)" stays one item.
# Formats that changed (PR 162: smart_health labels, zfs_pool ONLINE(errors), btrfs_health unreadable mounts) read the
# rows stored before the change as the same items, so the first run after it re-alerts nothing that is unchanged.
ITEM_RULES = {
    # ── Play 1 (hostname = the controller) ──
    'stale_backup': {'mode': 'list', 'sep': ' | ', 'item_subs': [(r' — .*$', '')]},   # "host — 5d ago (...)"
    # "core (400) — 40h old, limit 36h" -> "core (400)": a guest whose snapshot keeps ageing stays one item
    'pbs_backup_age': {'mode': 'list', 'sep': ' | ', 'item_subs': [(r' — .*$', '')]},
    'appliance_reachable': {'mode': 'list', 'sep': ', '},
    # The trailing "paused (intentional): ..." note (registry pauses, CHECK 28) is informational, never an item.
    'schedule_coverage': {'mode': 'list', 'sep': ', ', 'seg_subs': [(r'(^|; )paused \(intentional\): .*$', '')]},
    'unifi_device_health': {'mode': 'list', 'sep': ', '},
    'beszel_monitoring': {'mode': 'findings', 'sep': '; ',
                          'seg_subs': [(r'^Down \d+h: ', 'Down: ')],
                          'item_subs': [(r'^(Old agent: \S+) .*$', r'\1')]},
    'dozzle_agents': {'mode': 'findings', 'sep': '; '},
    'semaphore_templates': {'mode': 'findings', 'sep': '; ', 'labels': _SEMAPHORE_LABELS, 'skip': 'synced '},
    # CHECK 39 (filter_plugins/runner_deps.py): "ansible.mysql: missing, pinned 5.2.1; PyMySQL (pip): 1.1.0, pinned
    # 1.2.3" -> one item per finding; a new pin of the same package is a new item (worth one alert).
    'runner_dependencies': {'mode': 'list', 'sep': '; '},
    # ── Play 2 (per host) ──
    # "2 not running: a (missing), b (exited) | 1 unhealthy: c" -> "not running: a", "not running: b", "unhealthy: c"
    'docker_health': {'mode': 'findings', 'sep': ' | ', 'seg_subs': [(r'^\d+ ', '')],
                      'item_subs': [(r' \([^()]*\)$', '')]},
    # "failing: sda sdb; unreadable: sdc; prefail: nvme0" (before PR 162: "sda sdb", every disk failing). A disk
    # that moves from prefail to failing is a new item.
    'smart_health': {'mode': 'labelled', 'sep': '; ', 'inner': ' ', 'labels': ('failing', 'unreadable', 'prefail'),
                     'legacy_label': 'failing'},
    # "<pool>:<HEALTH>" per pool that is not ok, ONLINE with errors as "<pool>:ONLINE(errors)": pool + state
    'zfs_pool': {'mode': 'list', 'sep': ' '},
    # "/data: 1 error counters; /x: 2 error counters;" -> "/data", "/x" (the counter count is not the identity);
    # "device stats unreadable: / /data" -> "device stats unreadable: /", "device stats unreadable: /data"
    'btrfs_health': {'mode': 'labelled', 'sep': '; ', 'inner': ' ', 'labels': ('device stats unreadable',),
                     'item_subs': [(r';$', ''), (r': \d+ error counters$', '')]},
    # "2 OOM kills — processes: java, node" -> "java", "node": a process not killed last run is new. The count is
    # not; journal_errors (a count only) keeps its status key.
    'oom_kills': {'mode': 'list', 'sep': ', ', 'seg_subs': [(r'^\d+ OOM kills — (processes: )?', '')]},
    'known_hosts': {'mode': 'list', 'sep': ', '},
    'ssl_cert': {'mode': 'list', 'sep': ', ', 'item_subs': [(r' -?\d+d$', '')]},   # "name 12d" -> "name"
    # CHECK 38 (filter_plugins/hardware_resilience.py): "watchdog: set WATCHDOG_MODULE=sp5100_tco; sysctl: kernel.panic=10"
    # -> one item per gap; a gap that turns into "reboot pending: ..." after an apply is a new item (worth one alert).
    'hardware_resilience': {'mode': 'list', 'sep': '; '},
    # "pstore: dmesg-efi_pstore-1; archived: 1733750000; watchdog reset: boot <id>" -> one item per crash record
    'crash_records': {'mode': 'list', 'sep': '; '},
    # CHECK 41 (filter_plugins/db_coverage.py): "postgres: newapp (no backup); redis-db: no backup config" -> one item
    # per database / server
    'db_backup_coverage': {'mode': 'list', 'sep': '; '},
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
        text = _subs(text, rule.get('seg_subs'))     # on the whole detail
        items = [_subs(p, rule.get('item_subs')) for p in _split_top(text, rule['sep'])]
    elif rule['mode'] == 'labelled':
        for seg in _split_top(text, rule['sep']):
            label = next((lb for lb in rule['labels'] if seg.startswith(lb + ': ')), None)
            if label is not None:
                items += ['%s: %s' % (label, x) for x in _split_top(seg[len(label) + 2:], rule['inner'])]
            elif ':' not in seg and rule.get('legacy_label') and not seg.endswith('task failed'):
                items += ['%s: %s' % (rule['legacy_label'], x) for x in _split_top(seg, rule['inner'])]
            else:
                items.append(_subs(seg, rule.get('item_subs')))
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


ALERT_ITEMS_MAX = 10
_LONG_ID_RE = re.compile(r'\b([0-9a-f]{8})-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}\b')
_ARCHIVED_RE = re.compile(r'^archived: (\d{10})$')


def _alert_item(text):
    """An item as a person reads it: a boot id or UUID by its first 8 characters, a saved crash trace by its time."""
    m = _ARCHIVED_RE.match(text)
    if m:
        saved = datetime.fromtimestamp(int(m.group(1)), timezone.utc)
        return 'crash trace saved %s' % saved.strftime('%Y-%m-%d %H:%M UTC')
    return _LONG_ID_RE.sub(r'\1', text)


def _bullets(items):
    lines = ['• ' + _alert_item(i) for i in items[:ALERT_ITEMS_MAX]]
    return lines + (['… +%d more' % (len(items) - ALERT_ITEMS_MAX)] if len(items) > ALERT_ITEMS_MAX else [])


def health_alert_text(issue):
    """The text of one check in a Discord alert, for an entry of health_alert_plan.

    Short findings stay one line: the detail alone when it already contains the value ("97.6% used of 12867MB"), else
    "value — detail". Anything longer is the value, one part per line, then one bullet per item. When the check was
    open before, only what is new is listed, with a count of the rest (all of it is on Needs Attention).
    """
    value, detail = (str(issue.get(k) or '') for k in ('value', 'detail'))
    rule = ITEM_RULES.get(issue.get('check_name')) or {}
    new = issue.get('new_items') or []
    items = _split_top(detail, rule.get('sep', '; ')) if rule.get('sep') != ' ' else [detail]
    one_line = detail if detail and value in detail else ' — '.join(t for t in (value, detail) if t)
    if not new and (len(items) < 2 or len(one_line) <= 80):
        return _alert_item(one_line)
    lines = [] if value and value in detail else [_alert_item(p) for p in _split_top(value, '; ')]
    if new:
        every = health_items(detail, issue.get('check_name'))
        older = len(_readable(every, every)) - len(new)
        lines += ['**New**'] + _bullets(new)
        if older > 0:
            lines.append('%d older, still open' % older)
    else:
        lines += _bullets(items)
    return '\n'.join(lines)


def unsuperseded_failures(failures, successes, key, order):
    """The failures that no LATER success of the same job has cleared, in their given order.

    failures  -- failed runs: mappings with the key fields and the order field
    successes -- successful runs of any job (or only the latest one per job): mappings with the key fields and the
                 order field. A run that carries a status counts only when that status is 'success' (a stopped or
                 failed run never clears anything); one without a status is taken as a success.
    key       -- the field (or list of fields) that names the job, e.g. ['template_id'] or
                 ['application', 'hostname', 'type', 'subtype']; compared as text
    order     -- the field that orders runs of a job (a Semaphore task id, a timestamp in one fixed text format).
                 A success clears a failure only when its value is strictly greater: an earlier or equal one does not.

    A missing (None) key field or order value never matches, so such a failure stays open, as the Cleanup's SQL
    keeps a row with a NULL key.
    """
    fields = [key] if isinstance(key, str) else list(key)

    def job(run):
        values = [run.get(f) for f in fields]
        return None if any(v is None for v in values) else tuple(str(v) for v in values)

    latest = {}
    for s in successes or []:
        if not isinstance(s, Mapping) or str(s.get('status', 'success')) != 'success':
            continue
        k, o = job(s), s.get(order)
        if k is None or o is None:
            continue
        if k not in latest or o > latest[k]:
            latest[k] = o
    out = []
    for f in failures or []:
        k, o = job(f), f.get(order)
        if k is None or o is None or k not in latest or not latest[k] > o:
            out.append(f)
    return out


def failures_health_row(failures, open_failures, check_name, label, status, sep=', '):
    """The health row of a "failed runs since the last check" check (CHECK 1, CHECK 4).

    failures       -- every new failure since the last check (each one is still sent to Discord)
    open_failures  -- those not yet superseded (unsuperseded_failures)
    label          -- the field that names a failure in the detail (a template name, a maintenance line)
    status         -- the status while any failure is open ('critical', 'warning')

    Open failures: status, value "<open> failed", detail = their names (plus the superseded ones, named as such).
    All superseded: ok, value "0 failed", detail "<N> failed since last check, all superseded by later successful
    runs: <names>". None: ok, "0 failed", "no failures" (as before).
    """
    failures = list(failures or [])
    open_failures = list(open_failures or [])
    superseded = [f for f in failures if f not in open_failures]

    def names(rows):
        return sep.join(str(r.get(label) if r.get(label) is not None else 'Unknown') for r in rows)

    row = {'check_name': check_name, 'value': '%d failed' % len(open_failures)}
    if open_failures:
        detail = names(open_failures)
        if superseded:
            detail += ' (%d more superseded by later successful runs: %s)' % (len(superseded), names(superseded))
        row.update(status=status, detail=detail)
    elif superseded:
        row.update(status='ok', detail='%d failed since last check, all superseded by later successful runs: %s'
                   % (len(superseded), names(superseded)))
    else:
        row.update(status='ok', detail='no failures')
    return {k: row[k] for k in ('check_name', 'status', 'value', 'detail')}


def schedule_coverage_split(uncovered, registry_templates):
    """CHECK 28: split live templates without an active schedule into truly missing and deliberately paused.

    `uncovered` are live templates (dicts with `name`) that have no active schedule and are not exempt by their
    playbook. A template counts as paused only when the registry (vars/configs/semaphore_templates.yaml) lists at
    least one schedule for it and EVERY one of them is `active: false` (a pause recorded with `paused_reason`). Any
    other uncovered template is missing, as before, including one whose registry schedule is active but whose live
    schedule was switched off by hand: that mismatch stays a warning here and is drift in CHECK 34.
    Returns {"missing": [template, ...], "paused": [template, ...]}, both in input order."""
    reg = {t.get('name'): (t.get('schedule') or []) for t in (registry_templates or [])}
    missing, paused = [], []
    for t in uncovered or []:
        sched = reg.get(t.get('name')) or []
        if sched and all(s.get('active', True) is False for s in sched):
            paused.append(t)
        else:
            missing.append(t)
    return {'missing': missing, 'paused': paused}


def updates_paused(registry_templates, group_names):
    """CHECK 35: True when every OS update job of a host is paused or leaves it out, so no scheduled run will reboot it.

    The jobs are the registry's update_systems.yaml templates whose hosts_variable names one of the host's groups
    (update_scope=software only updates an application and never reboots). `:!<group>` in the arguments leaves the hosts
    of that group out. Without any such job: False."""
    groups = set(group_names or [])
    named, jobs = False, []
    for t in registry_templates or []:
        args = str(t.get('arguments') or '')
        hosts = re.search(r'hosts_variable=([\w:]+)', args)
        if (t.get('playbook') == 'update_systems.yaml' and hosts and 'update_scope=software' not in args
                and set(hosts.group(1).split(':')) & groups):
            named = True
            if not set(re.findall(r':!(\w+)', args)) & groups:
                jobs.append(t)
    return named and not schedule_coverage_split(jobs, jobs)['missing']


def _short(hostname):
    return str(hostname or '').split('.')[0]


def _owner_live(owner, hostname, ctx):
    """True when `owner` (a key of ctx) pages for this host: ctx[owner] is '*' (every host, e.g. the Beszel hub's
    network monitors) or a list of inventory short names. An owner ctx does not know never silences health."""
    hosts = (ctx or {}).get(owner)
    if hosts is None:
        return False
    return hosts == '*' or _short(hostname) in hosts


def health_owned_checks(hostname, owners, ctx):
    """Checks another pager owns WHOLE on this host (O4, health_alert_owners): health records them but does not send
    them to Discord, nor their recovery. A check owned only in parts (a dict owner) is not listed here."""
    return sorted(check for check, owner in (owners or {}).items()
                  if isinstance(owner, str) and _owner_live(owner, hostname, ctx))


def health_paged_issues(issues, hostname, owners, ctx):
    """O4 'one pager per signal': the issues health itself sends to Discord for one host.

    owners (group_vars/all/40_health.yaml health_alert_owners) maps a check to the pager that owns it:
      "<owner>"               the whole check (disk_space: beszel)
      {"<part>": "<owner>"}   only that part of the row (docker_health: {unhealthy: beszel})
    ctx maps each owner to the hosts it covers (see _owner_live). A row of a whole-owned check is dropped. A row with
    `parts` (a list of {part, status, value, detail}, written by the check) loses the owned parts: dropped when no
    non-ok part is left, else re-built from what is left (status = worst left, value and detail joined with
    `parts_sep`). A row without `parts` whose owner is a dict is sent unchanged (never silence what can't be split).
    Every row is still written to the logging DB / Needs Attention by the caller; this only decides who pages."""
    out = []
    for row in issues or []:
        if not isinstance(row, Mapping):
            continue
        owner = (owners or {}).get(row.get('check_name'))
        if isinstance(owner, str):
            if _owner_live(owner, hostname, ctx):
                continue
            out.append(row)
            continue
        if not isinstance(owner, Mapping) or not row.get('parts'):
            out.append(row)
            continue
        left = [p for p in row['parts'] if not (p.get('part') in owner and _owner_live(owner[p['part']], hostname, ctx))]
        bad = [p for p in left if p.get('status', 'ok') != 'ok']
        if not bad:
            continue
        if len(left) == len(row['parts']):
            out.append(row)
            continue
        sep = row.get('parts_sep', ' | ')
        trimmed = dict(row)
        trimmed['status'] = max((p['status'] for p in bad), key=_rank)
        trimmed['value'] = ', '.join(p.get('value', '') for p in bad if p.get('value'))
        trimmed['detail'] = sep.join(p.get('detail', '') for p in bad if p.get('detail'))
        out.append(trimmed)
    return out


def _labelled(pairs):
    """["<label>: <a>, <b>", ...] for every (label, names, separator) that has names."""
    return ['%s: %s' % (label, sep.join(str(n) for n in names)) for label, names, sep in pairs if names]


def beszel_findings(result):
    """CHECK 32: the differences files/beszel/beszel_sync.py reports, one line per kind (its JSON result)."""
    details, counts, state = result['details'], result['counts'], result['health']
    out = _labelled([('Missing from hub', details['missing'], ', '),
                     ('Wrong name/address', details['changed'], ', '),
                     ('In hub, no definition', details['orphans'], ', ')])
    for label, keys in (('Alerts to fix', ('alert_creates', 'alert_updates', 'alert_deletes')),
                        ('Network monitors to fix', ('monitor_creates', 'monitor_updates')),
                        ('Network monitors not in the definitions', ('monitor_extras',))):
        count = sum(counts.get(k) or 0 for k in keys)
        if count:
            out.append('%s: %d' % (label, count))
    if result['webhook_missing']:
        out.append('Hub has no Discord notification target')
    out += ['Down %sh: %s' % (d['hours'], d['name']) for d in state['down']]
    out += ['Old agent: %s %s (hub %s)' % (o['name'], o['version'], o['hub']) for o in state['outdated']]
    return out


def dozzle_findings(result):
    """CHECK 33: the differences tasks/monitoring/dozzle_sync.yaml found (_dozzle_result), one line per kind."""
    out = _labelled([('Missing from the hub', result['missing'], ', '),
                     ('On the hub, no definition', result['extra'], ', '),
                     ('Agent not answering from the hub', result['unreachable'], ', '),
                     ('unRAID agent not named by its FQDN', result['names_drift'], ', '),
                     ('unRAID agent template unreadable', result['names_unreadable'], ', ')])
    if result['rules_drift']:
        out.append('Container alert rules differ from the repo')
    if result['rules_unmounted']:
        out.append('Hub has no /data mount, so it cannot load the alert rules')
    if result.get('refused'):
        out.append('Agent list fix would be refused: %s' % result['refuse_reason'])
    return out


# CHECK 34: the lists in files/semaphore/semaphore_templates_sync.py's result, in the order of _SEMAPHORE_LABELS, with
# the separator of each (names use ', '; entries that explain themselves use '; ').
_SEMAPHORE_LISTS = (('extra', ', '), ('missing', ', '), ('changed', '; '), ('schedules_missing', '; '),
                    ('schedules_changed', '; '), ('schedules_extra', '; '), ('duplicates', ', '), ('problems', '; '),
                    ('objects_missing', ', '), ('objects_changed', '; '), ('objects_extra', ', '))


def semaphore_findings(result):
    """CHECK 34: where the live Semaphore project differs from the registry, one line per kind (the sync's JSON result)."""
    details = result['details']
    return _labelled([(label, details.get(key), sep)
                      for label, (key, sep) in zip(_SEMAPHORE_LABELS, _SEMAPHORE_LISTS, strict=True)])


def findings_health_row(findings, check_name, synced=()):
    """The health row of a drift check: check_warning with every finding, else ok "in sync".

    synced  names the check corrected itself (CHECK 34's template descriptions): said in the row, never a finding.
    """
    fixed = 'synced %d description(s)' % len(synced)
    return {'check_name': check_name,
            'status': 'check_warning' if findings else 'ok',
            'value': '%d finding(s)' % len(findings) if findings else fixed if synced else 'in sync',
            'detail': '; '.join(list(findings) + (['%s: %s' % (fixed, ', '.join(synced))] if synced else []))}


class FilterModule(object):
    def filters(self):
        return {
            'beszel_findings': beszel_findings,
            'dozzle_findings': dozzle_findings,
            'semaphore_findings': semaphore_findings,
            'findings_health_row': findings_health_row,
            'health_alert_plan': health_alert_plan,
            'health_alert_text': health_alert_text,
            'unsuperseded_failures': unsuperseded_failures,
            'failures_health_row': failures_health_row,
            'schedule_coverage_split': schedule_coverage_split,
            'updates_paused': updates_paused,
            'health_owned_checks': health_owned_checks,
            'health_paged_issues': health_paged_issues,
        }

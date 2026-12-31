"""PBS backup age: the newest snapshot of every guest a Proxmox backup job covers, against the job's schedule.

Health CHECK 23b (tasks/health/23b_pbs_backup_age.yaml). New logic, with direct unit tests
(tests/filter_plugins/test_pbs_backup_age.py). Pure Python with no Ansible imports.

Everything comes from the PVE API of each endpoint (the cluster VIP and every standalone node), no PBS login:
  jobs       GET /cluster/backup                                   (id, enabled, schedule, storage, all, vmid, pool,
                                                                    exclude, node)
  storages   GET /storage, the ones with type pbs                  (their ids)
  resources  GET /cluster/resources?type=vm                        (vmid, name, type qemu|lxc, node, pool, template)
  content    GET /nodes/<node>/storage/<pbs storage>/content?content=backup, per PBS storage
                                                                   (vmid, ctime, format pbs-vm|pbs-ct)

Usage (Ansible):
    {{ _pba_endpoints | pbs_backup_age_plan(now_epoch, pbs_backup_age_max_hours, parked_short_names) }}
"""

import math
import re

_DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']
_DAY_SPEC = re.compile(r'^((?:mon|tue|wed|thu|fri|sat|sun)(?:\.\.(?:mon|tue|wed|thu|fri|sat|sun))?'
                       r'(?:,(?:mon|tue|wed|thu|fri|sat|sun)(?:\.\.(?:mon|tue|wed|thu|fri|sat|sun))?)*)\b')


def _weekdays(spec):
    """The set of weekdays a PVE calendar day spec names: 'sun', 'mon..fri', 'sat,sun', 'mon,wed..fri'."""
    out = set()
    for part in spec.split(','):
        if '..' in part:
            a, b = part.split('..')
            i, j = _DAYS.index(a), _DAYS.index(b)
            rng = range(i, j + 1) if i <= j else list(range(i, 7)) + list(range(0, j + 1))
            out.update(_DAYS[k] for k in rng)
        else:
            out.add(part)
    return out


def pve_schedule_max_hours(schedule, daily_max_hours):
    """How old the newest snapshot may be for a job on this PVE calendar schedule, in hours.

    A daily schedule ('01:00', '*-*-* 01:00', 'daily', anything without a day-of-week spec) gets daily_max_hours.
    A day-of-week spec gets the longest gap between its days plus the same slack daily_max_hours adds to a day:
    'sun 01:00' -> 7 days, 'mon..fri' -> 3 days (Friday to Monday), 'sat,sun' -> 6 days. 'weekly' is 7 days and
    'monthly' 31. An unknown form counts as daily, so a stale backup alerts rather than goes silent.
    """
    slack = float(daily_max_hours) - 24
    text = str(schedule or '').strip().lower()
    if text == 'weekly':
        return 7 * 24 + slack
    if text == 'monthly':
        return 31 * 24 + slack
    m = _DAY_SPEC.match(text)
    if not m:
        return float(daily_max_hours)
    days = sorted(_DAYS.index(d) for d in _weekdays(m.group(1)))
    gaps = [(days[(i + 1) % len(days)] - d) % 7 or 7 for i, d in enumerate(days)]
    return max(gaps) * 24 + slack


def _ids(value):
    """'101,102' or [101, 102] or 101 -> {101, 102}."""
    if value in (None, ''):
        return set()
    if isinstance(value, (list, tuple)):
        parts = value
    else:
        parts = str(value).split(',')
    return {int(p) for p in parts if str(p).strip().isdigit()}


def _job_guests(job, guests):
    """The existing, non-template guests a backup job selects (all / pool / vmid list, minus exclude, on its node)."""
    pool = job.get('pool')
    exclude = _ids(job.get('exclude'))
    node = job.get('node')
    chosen = []
    for g in guests:
        if node and g.get('node') != node:
            continue
        if str(job.get('all', 0)) in ('1', 'True', 'true'):
            hit = True
        elif pool:
            hit = g.get('pool') == pool
        else:
            hit = int(g['vmid']) in _ids(job.get('vmid'))
        if hit and int(g['vmid']) not in exclude:
            chosen.append(g)
    return chosen


def _fmt_hours(hours):
    return '%dh' % int(math.floor(hours)) if hours < 72 else '%.1fd' % (hours / 24)


def pbs_backup_age_plan(endpoints, now_epoch, daily_max_hours=36, parked_names=None):
    """Per endpoint, every guest a PBS backup job covers, with the age of its newest snapshot.

    endpoints: [{endpoint, error, jobs, storages (PBS storage ids), resources, content: {storage: [entries]}}]
      error: a message when the endpoint could not be read (each such endpoint is one item)
    parked_names: short names of parked guests (left alone on purpose; not checked)

    Returns {'checked': n, 'stale': [item, ...], 'row': {check_name, status, value, detail}}. Each item reads
    "<name> (<vmid>) — <why>"; the item rule in filter_plugins/health.py keeps the part before " — ", so a guest
    that stays stale is one item and alerts once. A guest is stale when it has no snapshot on the job's PBS storage
    or its newest one is older than the strictest limit of the jobs that cover it (pve_schedule_max_hours).
    Disabled jobs, jobs to a non-PBS storage, templates, parked guests and vmids that no longer exist are skipped.
    """
    parked = {str(n).split('.')[0] for n in (parked_names or [])}
    now = float(now_epoch)
    items = []
    checked = 0
    for ep in endpoints or []:
        name = ep.get('endpoint', '?')
        if ep.get('error'):
            items.append('%s endpoint — %s' % (name, ep['error']))
            continue
        pbs = set(ep.get('storages') or [])
        guests = [g for g in ep.get('resources') or []
                  if g.get('type') in ('qemu', 'lxc') and not g.get('template')
                  and str(g.get('name', '')).split('.')[0] not in parked]
        # (vmid, type) -> {'guest', 'max', 'storages'}
        covered = {}
        for job in ep.get('jobs') or []:
            if str(job.get('enabled', 1)) in ('0', 'False', 'false') or job.get('storage') not in pbs:
                continue
            limit = pve_schedule_max_hours(job.get('schedule'), daily_max_hours)
            for g in _job_guests(job, guests):
                key = (int(g['vmid']), g['type'])
                entry = covered.setdefault(key, {'guest': g, 'max': limit, 'storages': set()})
                entry['max'] = min(entry['max'], limit)
                entry['storages'].add(job['storage'])
        content = ep.get('content') or {}
        for (vmid, gtype), entry in sorted(covered.items()):
            checked += 1
            fmt = 'pbs-vm' if gtype == 'qemu' else 'pbs-ct'
            times = [float(s['ctime']) for st in entry['storages'] for s in content.get(st) or []
                     if int(s.get('vmid', -1)) == vmid and s.get('format', fmt) == fmt and s.get('ctime')]
            label = '%s (%d)' % (entry['guest'].get('name') or 'vm', vmid)
            if not times:
                items.append('%s — no snapshot' % label)
                continue
            age = (now - max(times)) / 3600
            if age > entry['max']:
                items.append('%s — %s old, limit %s' % (label, _fmt_hours(age), _fmt_hours(entry['max'])))
    items.sort()
    if items:
        unread = [ep.get('endpoint', '?') for ep in endpoints or [] if ep.get('error')]
        stale = len(items) - len(unread)
        said = ['%d of %d stale: newest backup missing or older than its job allows' % (stale, checked)] if stale else []
        said += ['could not check %s' % ', '.join(unread)] if unread else []
        value = '; '.join(said)
        row = {'check_name': 'pbs_backup_age', 'status': 'warning', 'value': value, 'detail': ' | '.join(items)}
    else:
        row = {'check_name': 'pbs_backup_age', 'status': 'ok', 'value': '%d guests ok' % checked, 'detail': ''}
    return {'checked': checked, 'stale': items, 'row': row}


class FilterModule:
    def filters(self):
        return {'pbs_backup_age_plan': pbs_backup_age_plan}

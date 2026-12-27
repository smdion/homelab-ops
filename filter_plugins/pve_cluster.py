"""PVE cluster report: vars/definitions/pve_cluster.yaml and the pve_node blocks of hosts.yaml against the live
cluster (plan Phase 3 PR 16, owner decision D7). Report only: nothing here writes, and the play that calls it
(tasks/pve/pve_cluster_report.yaml, maintain_pve.yaml) has no apply path yet.

Pure Python with no Ansible imports, unit-tested in tests/filter_plugins/test_pve_cluster.py.

Usage (Ansible):
    {{ pve_cluster | pve_cluster_report(pve_definitions, _pc_cluster, _pc_standalone, _pc_nodes,
                                        host_definitions, vm_definitions, proxmox_notify_targets) }}

Inputs (built by tasks/pve/pve_cluster_report.yaml):
    cluster     {api path: data, or None when the read failed}, read over the cluster VIP
    standalone  {node: {api path: data or None}}, read over each standalone node's own API
    nodes       {node: {'reachable': bool, 'lines': [key=value, ...]}}: the read-only shell probe on each node
                (NUT mode and MONITOR lines without credentials, nut-monitor state, whether the UPS server
                answers, and on one cluster node the pool lines of user.cfg)

Returns {'in_sync', 'findings', 'notes', 'sections'}: findings are drift ("<section>: <text>"), notes are facts the
report states without calling them drift (the API token privilege separation, #88).
"""

from collections.abc import Mapping

NUT_PORT = 3493


def _kv(value):
    """'a=1,b=2' (a PVE property string) as a dict; a dict stays a dict. Numbers become ints."""
    if isinstance(value, Mapping):
        return {k: _num(v) for k, v in value.items()}
    out = {}
    for part in str(value or '').split(','):
        if '=' in part:
            k, v = part.split('=', 1)
            out[k.strip()] = _num(v.strip())
    return out


def _num(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, str) and value.lstrip('-').isdigit():
        return int(value)
    return value


def _csv_set(value):
    if isinstance(value, (list, tuple)):
        return sorted(str(v) for v in value)
    return sorted(p for p in str(value or '').split(',') if p)


def _same(want, got, key=None):
    """Equal, the way PVE spells things: content lists are sets, property strings are dicts, 1 == '1'."""
    if key == 'content':
        return _csv_set(want) == _csv_set(got)
    if isinstance(want, Mapping):
        got = _kv(got) if not isinstance(got, Mapping) else got
        return all(_same(v, got.get(k), k) for k, v in want.items())
    if isinstance(want, (list, tuple)):
        return isinstance(got, (list, tuple)) and sorted(map(str, want)) == sorted(map(str, got))
    return str(_num(want)) == str(_num(got))


def _show(value):
    if isinstance(value, Mapping):
        return ','.join('%s=%s' % (k, _show(v)) for k, v in sorted(value.items()))
    if isinstance(value, (list, tuple)):
        return ','.join(sorted(map(str, value)))
    return 'absent' if value is None else str(value)


def _diff_fields(want, got, label):
    """'<label> <key>: <live> (want <desired>)' for each desired key that differs."""
    out = []
    for k, v in (want or {}).items():
        live = got.get(k) if isinstance(got, Mapping) else None
        if not _same(v, live, k):
            out.append('%s %s: %s (want %s)' % (label, k, _show(live), _show(v)))
    return out


def _read(reads, path, label, findings):
    data = (reads or {}).get(path)
    if data is None:
        findings.append('%s: could not read %s' % (label, path))
    return data


# ── Sections ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _storage(want, live, label):
    out = []
    by_id = {s.get('storage'): s for s in live or []}
    for sid, spec in (want or {}).items():
        if sid not in by_id:
            out.append('%s %s: missing' % (label, sid))
            continue
        out += _diff_fields(spec, by_id[sid], '%s %s' % (label, sid))
    out += ['%s %s: not in pve_cluster.yaml (type %s)' % (label, sid, by_id[sid].get('type'))
            for sid in sorted(set(by_id) - set(want or {}))]
    return out


def _pool_jobs(want, defaults, live, label):
    out = []
    jobs = [j for j in live or [] if j.get('type', 'vzdump') == 'vzdump']
    by_pool = {}
    for j in jobs:
        by_pool.setdefault(j.get('pool'), []).append(j)
    for spec in want or []:
        full = dict(defaults or {}, **spec)
        found = by_pool.get(spec['pool'], [])
        if not found:
            out.append('%s pool %s: no job' % (label, spec['pool']))
            continue
        if len(found) > 1:
            out.append('%s pool %s: %d jobs (%s)' % (label, spec['pool'], len(found),
                                                     ','.join(str(j.get('id')) for j in found)))
        out += _diff_fields(full, found[0], '%s pool %s' % (label, spec['pool']))
    wanted = {s['pool'] for s in want or []}
    for j in jobs:
        if j.get('pool') not in wanted:
            sel = ('pool %s' % j['pool']) if j.get('pool') else ('vmid %s' % j.get('vmid', 'all'))
            out.append('%s %s (%s): not in pve_cluster.yaml' % (label, j.get('id'), sel))
    return out


def _guest_backups(node, host_definitions, vm_definitions):
    """The PBS jobs a standalone node's guests declare in hosts.yaml (backup: {pbs: {schedule, storage}})."""
    out = []
    for name, d in sorted((host_definitions or {}).items()):
        lxc = d.get('lxc') if isinstance(d, Mapping) else None
        pbs = ((d.get('backup') or {}) if isinstance(d, Mapping) else {}).get('pbs')
        if isinstance(lxc, Mapping) and lxc.get('node') == node and isinstance(pbs, Mapping):
            out.append(dict(pbs, guest=name))
    for name, d in sorted((vm_definitions or {}).items()):
        pbs = ((d.get('backup') or {}) if isinstance(d, Mapping) else {}).get('pbs')
        if isinstance(d, Mapping) and d.get('pve_target_node') == node and isinstance(pbs, Mapping):
            out.append(dict(pbs, guest=name))
    return out


def _uncovered_guests(vm_definitions, uncovered):
    """Guests that say `backup: {pbs: pool}` but that Proxmox lists as part of no backup job, for example because they
    are in no pool, or in the test pool. A defined guest that does not exist is not in that list."""
    live = {str(g.get('vmid')) for g in uncovered or []}
    return ['backup of %s (vmid %s): in no backup job, hosts.yaml says pbs: pool' % (name, d.get('vm_id'))
            for name, d in sorted((vm_definitions or {}).items())
            if isinstance(d, Mapping) and (d.get('backup') or {}).get('pbs') == 'pool' and str(d.get('vm_id')) in live]


def _standalone_jobs(declared, live, label):
    """Each guest-declared backup has an enabled job at its schedule and storage, and no job is undeclared. Which
    VMIDs a job covers is maintain_vm_hardware's LXC play (template 148)."""
    out = []
    jobs = [j for j in live or [] if j.get('type', 'vzdump') == 'vzdump']
    used = set()
    for b in declared:
        match = [j for j in jobs if j.get('schedule') == b.get('schedule') and j.get('storage') == b.get('storage')
                 and _same(1, j.get('enabled', 1))]
        if not match:
            out.append('%s %s: no enabled job at %s to %s' % (label, b['guest'], b.get('schedule'), b.get('storage')))
        used.update(id(j) for j in match)
    for j in jobs:
        if id(j) not in used:
            out.append('%s %s (%s, %s): no guest in hosts.yaml declares it' % (
                label, j.get('id'), j.get('schedule'), 'vmid ' + str(j.get('vmid', 'all'))))
    return out


def _empty(want, live, label):
    if live is None:
        return []
    if want in (None, []) and live:
        names = [str(x.get('id') or x.get('name') or x.get('rule') or x.get('zone') or x.get('vnet') or x.get('pos', '?'))
                 if isinstance(x, Mapping) else str(x) for x in live]
        return ['%s: %d live, want none (%s)' % (label, len(live), ','.join(names))]
    return []


def _access(want, cluster, notes):
    want = want or {}
    out = []
    users = cluster.get('/access/users')
    if users is not None:
        live = {u['userid'] for u in users}
        out += ['access user %s: missing' % u for u in sorted(set(want.get('users', [])) - live)]
        out += ['access user %s: not in pve_cluster.yaml' % u for u in sorted(live - set(want.get('users', [])))]
        out += ['access user %s: disabled' % u['userid'] for u in users
                if u['userid'] in want.get('users', []) and not _same(1, u.get('enable', 1))]
    groups = cluster.get('/access/groups')
    if groups is not None:
        live = {g['groupid']: _csv_set(g.get('users')) for g in groups}
        for g, members in (want.get('groups') or {}).items():
            if g not in live:
                out.append('access group %s: missing' % g)
            elif sorted(members or []) != live[g]:
                out.append('access group %s: members %s (want %s)' % (g, _show(live[g]), _show(members or [])))
        out += ['access group %s: not in pve_cluster.yaml' % g for g in sorted(set(live) - set(want.get('groups') or {}))]
    realms = cluster.get('/access/domains')
    if realms is not None:
        live = {r['realm']: r.get('type') for r in realms}
        for r, t in (want.get('realms') or {}).items():
            if live.get(r) != t:
                out.append('access realm %s: %s (want %s)' % (r, live.get(r, 'missing'), t))
        out += ['access realm %s: not in pve_cluster.yaml' % r for r in sorted(set(live) - set(want.get('realms') or {}))]
    roles = cluster.get('/access/roles')
    if roles is not None:
        live = {r['roleid'] for r in roles if not _same(1, r.get('special', 0))}
        out += ['access role %s: missing' % r for r in sorted(set(want.get('custom_roles', [])) - live)]
        out += ['access role %s: custom role not in pve_cluster.yaml' % r
                for r in sorted(live - set(want.get('custom_roles', [])))]
    acl = cluster.get('/access/acl')
    if acl is not None:
        key = ('path', 'type', 'ugid', 'roleid')
        live = {tuple(str(a.get(k)) for k in key) for a in acl}
        wanted = {tuple(str(a.get(k)) for k in key) for a in want.get('acl', [])}
        out += ['access acl %s %s %s %s: missing' % w for w in sorted(wanted - live)]
        out += ['access acl %s %s %s %s: not in pve_cluster.yaml' % w for w in sorted(live - wanted)]
    tokens = {}
    for path, data in cluster.items():
        if path.startswith('/access/users/') and path.endswith('/token') and data is not None:
            user = path[len('/access/users/'):-len('/token')]
            for t in data:
                tokens['%s!%s' % (user, t['tokenid'])] = t
    if users is not None:
        for tid, spec in (want.get('tokens') or {}).items():
            if tid not in tokens:
                out.append('access token %s: missing' % tid)
                continue
            out += _diff_fields(spec, tokens[tid], 'access token %s' % tid)
        out += ['access token %s: not in pve_cluster.yaml' % t for t in sorted(set(tokens) - set(want.get('tokens') or {}))]
        for tid, t in sorted(tokens.items()):
            if _same(0, t.get('privsep', 1)):
                notes.append('access token %s: privsep 0, so it holds every right of %s (#88)'
                             % (tid, tid.split('!')[0]))
    return out


def _notifications(want, managed_targets, cluster):
    """Every endpoint and matcher is either a Discord one (proxmox_notifications.yaml, reconciled in detail by
    maintain_pve Play 4) or listed under pve_cluster.notifications. Anything else is drift."""
    want = want or {}
    out = []
    managed = {t['name'] for t in managed_targets or []}
    for kind in ('webhook', 'smtp', 'sendmail', 'gotify'):
        live = cluster.get('/cluster/notifications/endpoints/' + kind)
        if live is None:
            continue
        others = (want.get('endpoints') or {}).get(kind) or {}
        names = {e['name']: e for e in live}
        for name, e in sorted(names.items()):
            if kind == 'webhook' and name in managed:
                continue
            if name not in others:
                out.append('notification %s target %s: not in pve_cluster.yaml' % (kind, name))
            else:
                out += _diff_fields(others[name], e, 'notification %s target %s' % (kind, name))
        out += ['notification %s target %s: missing' % (kind, n) for n in sorted(set(others) - set(names))]
        if kind == 'webhook':
            out += ['notification webhook target %s: missing (Play 4 creates it)' % n
                    for n in sorted(managed - set(names))]
    matchers = cluster.get('/cluster/notifications/matchers')
    if matchers is not None:
        managed_m = {'route-' + n for n in managed}
        others = want.get('matchers') or {}
        names = {m['name']: m for m in matchers}
        for name, m in sorted(names.items()):
            if name in managed_m:
                continue
            if name not in others:
                out.append('notification matcher %s: not in pve_cluster.yaml' % name)
            else:
                out += _diff_fields(others[name], m, 'notification matcher %s' % name)
        out += ['notification matcher %s: missing' % n for n in sorted(set(others) - set(names))]
    return out


def _node_lines(probe):
    out = {}
    for line in (probe or {}).get('lines') or []:
        if '=' in line:
            k, v = line.split('=', 1)
            out.setdefault(k.strip(), []).append(v.strip())
    return out


def _ups(node, want, probe, host_ips):
    """The NUT client on a node (#81). want = pve_node.ups: {mode, monitor: '<ups>@<host key>'}; mode null =
    the owner has not decided, so the live config is reported as unknown."""
    label = 'node %s ups' % node
    if not (probe or {}).get('reachable'):
        return ['%s: node unreachable, NUT not read' % label]
    kv = _node_lines(probe)
    mode = (kv.get('nut_mode') or ['absent'])[0]
    monitors = kv.get('nut_monitor') or []
    service = (kv.get('nut_monitor_service') or ['unknown'])[0]
    answers = dict(a.split(' ', 1) for a in kv.get('nut_server_answers') or [] if ' ' in a)
    by_ip = {str(ip): k for k, ip in (host_ips or {}).items()}

    def live_text():
        parts = ['MODE=%s' % mode, 'nut-monitor %s' % service]
        for m in monitors:
            system, _, kind = (m.split(' ') + ['', ''])[:3]
            host = system.split('@', 1)[1].split(':')[0] if '@' in system else ''
            known = by_ip.get(host, 'no host in hosts.yaml')
            parts.append('MONITOR %s (%s, %s; server %s)' % (system, kind or '?', known,
                                                              'answers' if answers.get(host) == 'yes' else 'does not answer'))
        return '; '.join(parts)

    want = want if isinstance(want, Mapping) else {}
    if want.get('mode') is None:
        return ['%s: desired state not set (owner decision pending); live %s' % (label, live_text())]
    out = []
    if mode != want['mode']:
        out.append('%s: MODE=%s (want %s)' % (label, mode, want['mode']))
    if want['mode'] == 'none':
        return out
    target = want.get('monitor')
    if target:
        ups, _, key = target.partition('@')
        ip = (host_ips or {}).get(key)
        wanted = '%s@%s' % (ups, ip if ip else key)
        systems = [m.split(' ')[0] for m in monitors]
        if systems != [wanted]:
            out.append('%s: MONITOR %s (want %s = %s)' % (label, _show(systems) or 'none', target, wanted))
        elif answers.get(ip or key) != 'yes':
            out.append('%s: server %s does not answer on port %d' % (label, target, NUT_PORT))
    if service != 'active':
        out.append('%s: nut-monitor %s (want active)' % (label, service))
    return out


def _stale_pool_members(nodes, cluster, cluster_nodes):
    """user.cfg pool members that are no guest any more: the API hides them (#4). Read on the first cluster node
    that answered (user.cfg is cluster-replicated)."""
    resources = cluster.get('/cluster/resources?type=vm')
    lines = []
    for node in cluster_nodes:
        lines = _node_lines((nodes or {}).get(node)).get('pool') or []
        if lines:
            break
    if resources is None or not lines:
        return []
    vmids = {str(r.get('vmid')) for r in resources}
    out = []
    for line in lines:
        pool, _, members = line.partition(':')
        stale = [m for m in members.split(',') if m and m not in vmids]
        if stale:
            out.append('pool %s: stale members %s in user.cfg (no such guest)' % (pool, ','.join(stale)))
    return out


# ── The report ────────────────────────────────────────────────────────────────────────────────────────────────────


def pve_cluster_report(desired, pve_definitions, cluster, standalone, nodes, host_definitions=None,
                       vm_definitions=None, managed_targets=None, host_ips=None):
    """Compare the desired cluster (pve_cluster) and nodes (pve_definitions) with what was read live."""
    desired = desired or {}
    cluster = cluster or {}
    sections = {}
    reads = []

    def section(name, items):
        sections[name] = list(items)

    st = _read(cluster, '/storage', 'storage', reads)
    section('storage', _storage(desired.get('storage'), st, 'storage') if st is not None else [])
    jobs = _read(cluster, '/cluster/backup', 'backup_jobs', reads)
    uncovered = _read(cluster, '/cluster/backup-info/not-backed-up', 'backup_jobs', reads)
    section('backup_jobs', (_pool_jobs(desired.get('backup_jobs'), desired.get('backup_job_defaults'), jobs,
                                       'backup job') if jobs is not None else [])
            + _uncovered_guests(vm_definitions, uncovered))
    opts = _read(cluster, '/cluster/options', 'options', reads)
    section('options', _diff_fields(desired.get('options'), opts, 'option') if opts is not None else [])
    section('metric_servers', _empty(desired.get('metric_servers'),
                                     _read(cluster, '/cluster/metrics/server', 'metric_servers', reads),
                                     'metric servers'))
    section('ha_rules', _empty(desired.get('ha_rules'), _read(cluster, '/cluster/ha/rules', 'ha_rules', reads),
                               'HA rules'))
    section('replication', _empty(desired.get('replication'),
                                  _read(cluster, '/cluster/replication', 'replication', reads), 'replication jobs'))
    fw = desired.get('firewall') or {}
    fw_items = []
    for key, path in (('rules', '/cluster/firewall/rules'), ('groups', '/cluster/firewall/groups'),
                      ('ipsets', '/cluster/firewall/ipset'), ('aliases', '/cluster/firewall/aliases')):
        fw_items += _empty(fw.get(key, []), _read(cluster, path, 'firewall', reads), 'firewall ' + key)
    fw_opts = _read(cluster, '/cluster/firewall/options', 'firewall', reads)
    if fw_opts is not None and not _same(fw.get('enable', 0), fw_opts.get('enable', 0)):
        fw_items.append('firewall enable: %s (want %s)' % (fw_opts.get('enable', 0), fw.get('enable', 0)))
    section('firewall', fw_items)
    sdn = desired.get('sdn') or {}
    section('sdn', _empty(sdn.get('zones', []), _read(cluster, '/cluster/sdn/zones', 'sdn', reads), 'SDN zones')
            + _empty(sdn.get('vnets', []), _read(cluster, '/cluster/sdn/vnets', 'sdn', reads), 'SDN vnets'))
    ceph_items = []
    pools = next((v for k, v in cluster.items() if k.endswith('/ceph/pool')), None)  # /nodes/<online node>/ceph/pool
    if (desired.get('ceph') or {}).get('pools'):
        if pools is None:
            reads.append('ceph: could not read the Ceph pools')
        else:
            live = {p.get('pool_name'): p for p in pools}
            for name, spec in desired['ceph']['pools'].items():
                if name not in live:
                    ceph_items.append('ceph pool %s: missing' % name)
                else:
                    ceph_items += _diff_fields(spec, live[name], 'ceph pool %s' % name)
            ceph_items += ['ceph pool %s: not in pve_cluster.yaml' % n for n in sorted(live)
                           if n not in desired['ceph']['pools'] and not str(n).startswith('.')]
    networks = (desired.get('ceph') or {}).get('networks')
    if networks:
        value = next((v for k, v in cluster.items() if '/ceph/cfg/value?' in k), None)
        if value is None:
            reads.append('ceph: could not read the Ceph networks')
        else:                                   # ceph.conf [global]; the API answers with public-network
            live = {str(k).replace('-', '_'): v for k, v in (value.get('global') or {}).items()}
            ceph_items += _diff_fields(networks, live, 'ceph')
    section('ceph', ceph_items)
    notes = []
    section('access', _access(desired.get('access'), cluster, notes))
    section('notifications', _notifications(desired.get('notifications'), managed_targets, cluster))
    cluster_nodes = sorted(n for n, d in (pve_definitions or {}).items()
                           if isinstance(d, Mapping) and not d.get('standalone'))
    section('pools', _stale_pool_members(nodes, cluster, cluster_nodes))

    node_items = []
    for node, d in sorted((pve_definitions or {}).items()):
        if not isinstance(d, Mapping):
            continue
        if d.get('standalone'):
            sreads = (standalone or {}).get(node) or {}
            sdesired = ((desired.get('standalone') or {}).get(node)) or {}
            s_st = _read(sreads, '/storage', 'node %s storage' % node, reads)
            if s_st is not None:
                node_items += _storage(sdesired.get('storage'), s_st, 'node %s storage' % node)
            s_jobs = _read(sreads, '/cluster/backup', 'node %s backup_jobs' % node, reads)
            if s_jobs is not None:
                node_items += _standalone_jobs(_guest_backups(node, host_definitions, vm_definitions), s_jobs,
                                               'node %s backup job' % node)
            s_opts = _read(sreads, '/cluster/options', 'node %s options' % node, reads)
            if s_opts is not None:
                node_items += _diff_fields(sdesired.get('options'), s_opts, 'node %s option' % node)
            node_items += _empty([], _read(sreads, '/cluster/metrics/server', 'node %s metric_servers' % node, reads),
                                 'node %s metric servers' % node)
        else:
            cfg = cluster.get('/nodes/%s/config' % node)
            if cfg is None:
                reads.append('node %s: could not read /nodes/%s/config' % (node, node))
            elif str(cfg.get('wakeonlan', '')).split(',')[0].lower() != str(d.get('wol_mac', '')).lower():
                node_items.append('node %s wakeonlan: %s (want %s)' % (
                    node, cfg.get('wakeonlan', 'absent'), d.get('wol_mac', 'absent')))
        node_items += _ups(node, d.get('ups'), (nodes or {}).get(node), host_ips)
    section('nodes', node_items)
    section('reads', reads)

    findings = [f for items in sections.values() for f in items]
    return {'in_sync': not findings, 'findings': findings, 'notes': notes, 'sections': sections}


def pve_api_reads(results):
    """A registered uri loop as {path: data}, data None when the read failed. An item is the API path, or
    {'node': n, 'path': p} for per-node loops, which give {node: {path: data}}."""
    out = {}
    for r in results or []:
        item = r.get('item')
        ok = r.get('status') == 200 and isinstance(r.get('json'), Mapping)
        data = r['json'].get('data') if ok else None
        if isinstance(item, Mapping):
            out.setdefault(item['node'], {})[item['path']] = data
        else:
            out[item] = data
    return out


def pve_node_probes(results):
    """The registered shell probe loop (delegated to each node's inventory host) as
    {short node name: {'reachable': bool, 'lines': [...]}}."""
    out = {}
    for r in results or []:
        node = str(r.get('item', '')).split('.')[0]
        reachable = not r.get('unreachable') and r.get('rc') == 0
        out[node] = {'reachable': reachable, 'lines': list(r.get('stdout_lines') or []) if reachable else []}
    return out


class FilterModule(object):
    def filters(self):
        return {
            'pve_cluster_report': pve_cluster_report,
            'pve_api_reads': pve_api_reads,
            'pve_node_probes': pve_node_probes,
        }

"""Proxmox VE filters: VM hardware drift, LXC config drift, drift alert-on-change, the HA resource plan and the
resource pool membership (maintain_pve.yaml pool sync).

Each filter except drift_alert_plan (new logic, unit-tested only) replaces an inline Jinja program that used to
live in a playbook (named in its docstring) and returns exactly what that program returned after its
``to_json`` / ``from_json`` round trip. tests/filter_plugins/ renders the original
Jinja next to each filter on the same inputs and asserts equal results.

Pure Python with no Ansible imports. The helpers below copy the Jinja/Ansible
semantics the programs relied on (``default`` fires only on an undefined value,
``bool`` / ``int`` coercion, Jinja's case-insensitive ``unique`` and ``sort``).

Usage (Ansible):
    {{ vm_definitions | vm_hardware_targets(host_definitions, _hw_apis, _hw_names, _hw_cluster.results, pve_cpu_type) }}
"""

import operator
import re
from collections.abc import Mapping

# A value the Jinja program would have seen as undefined; it only fails when used (as Jinja's Undefined does).
_UNDEF = object()

_BOOL_TRUE = ('on', '1', 'true', 'yes')

# Drive keys that carry pve_disk_flags (cd-roms are skipped by the callers)
DISK_RE = '^(scsi|virtio|sata|ide)[0-9]+$'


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
    """Jinja's ``int`` filter: int(), else int(float()), else 0. An undefined value is an error."""
    if value is _UNDEF:
        raise ValueError('undefined value where a number is required')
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


def _first(items, what):
    for item in items:
        return item
    raise ValueError('no %s found' % what)


def _drive_flags(flags):
    """['discard=on', 'ssd=1'] from pve_disk_flags {discard: on, ssd: 1}."""
    return ['%s=%s' % (k, v) for k, v in flags.items()]


def _missing_flags(drive, flags):
    """The pve_disk_flags keys a drive string ('<volume>,opt=val,...') lacks or has with another value."""
    opts = {}
    for kv in str(drive).split(',')[1:]:
        if '=' in kv:
            opts[kv.split('=')[0]] = kv.split('=')[1]
    return [k for k, v in flags.items() if str(opts.get(k)) != str(v)]


# ── maintain_vm_hardware.yaml: VMs ──────────────────────────────────────────────


def vm_hardware_targets(vm_definitions, host_definitions, apis, names, cluster_results, default_cpu):
    """The VMs whose hardware is managed, matched to the live cluster (task "Select target VMs").

    Candidates: vm_definitions entries with vm_id + vm_cores (vm_sockets, vm_memory_mb, vm_cpu_type,
    vm_protection, pve_target_node) and host_definitions entries with a ``vm_hardware`` block
    {vmid, cores, sockets, memory_mb, cpu_type}. ``names`` (list) limits them by key when non-empty.

    apis            -- _pve_apis: {'cluster': {...}, '<standalone node>': {...}}; a VM is looked up on its
                       pve_target_node when that is a key here, else on 'cluster'
    cluster_results -- results of the /cluster/resources?type=vm loop over the apis keys
                       ([{item: <api key>, json: {data: [{vmid, name, node, status}]}}])
    default_cpu     -- pve_cpu_type: the CPU type of a VM whose definition names none

    Returns [{name, vmname, api, vmid, node, status, want: {cores, sockets, memory, cpu[, protection]}}],
    one per candidate per matching live VM, in definition order.
    """
    cands = []
    for name, d in vm_definitions.items():
        if not isinstance(d, Mapping) or 'vm_id' not in d or 'vm_cores' not in d:
            continue
        node = d.get('pve_target_node', '')
        api = d['pve_target_node'] if node in apis and node != 'cluster' else 'cluster'
        protection = '' if 'vm_protection' not in d else (1 if _to_bool(d['vm_protection']) else 0)
        cands.append({'name': name, 'api': api, 'vmid': d['vm_id'], 'cores': d['vm_cores'],
                      'sockets': d.get('vm_sockets', 1), 'memory': d.get('vm_memory_mb', _UNDEF),
                      'cpu': d.get('vm_cpu_type', default_cpu), 'protection': protection})
    for name, d in host_definitions.items():
        if not isinstance(d, Mapping) or 'vm_hardware' not in d:
            continue
        hw = d['vm_hardware']
        cands.append({'name': name, 'api': 'cluster', 'vmid': hw.get('vmid', _UNDEF), 'cores': hw.get('cores', _UNDEF),
                      'sockets': hw.get('sockets', 1), 'memory': hw.get('memory_mb', _UNDEF),
                      'cpu': hw.get('cpu_type', default_cpu), 'protection': ''})
    out = []
    for c in cands:
        if names and c['name'] not in names:
            continue
        if c['vmid'] is _UNDEF:
            raise ValueError('%s: vm_hardware has no vmid' % c['name'])
        res = _first((r for r in cluster_results if r.get('item') == c['api']), 'result for API ' + str(c['api']))
        for r in res['json']['data']:
            if str(r['vmid']) != str(c['vmid']):
                continue
            want = {'cores': _to_int(c['cores']), 'sockets': _to_int(c['sockets']), 'memory': _to_int(c['memory']),
                    'cpu': str(c['cpu'])}
            # protection is only managed when the definition sets it
            if len(str(c['protection'])) > 0:
                want['protection'] = _to_int(c['protection'])
            out.append({'name': c['name'], 'vmname': r.get('name', c['name']), 'api': c['api'], 'vmid': r['vmid'],
                        'node': r['node'], 'status': r['status'], 'want': want})
    return out


def _vm_read(reads, vmid, what):
    return _first((r for r in reads if r['item']['vmid'] == vmid and r['item']['what'] == what),
                  '%s read for VM %s' % (what, vmid))['json']['data']


def vm_hardware_plan(targets, reads, hw_keys, disk_re, disk_flags):
    """Drift and pending state per target VM (task "Compute drift and pending state").

    targets    -- vm_hardware_targets output
    reads      -- results of the config/pending GET loop: [{item: {vmid, what: config|pending}, json: {data}}];
                  config data is the qemu config dict, pending data a list of {key, value[, pending]}
    hw_keys    -- settings that only apply after a restart (_hw_hw_keys: cores, sockets, memory, cpu)
    disk_re    -- drive keys that must carry disk_flags (_hw_disk_re)
    disk_flags -- pve_disk_flags, e.g. {discard: 'on', ssd: 1}

    Returns each target plus
      cur      {cores, sockets, memory, cpu, protection} live (cpu = the type part of the cpu option, default kvm64)
      diff     {key: wanted value} for every wanted setting that differs, and for every non-cdrom drive missing a
               disk flag: the drive string rewritten with the flags (compared against its pending value when queued)
      hw_diff  the part of diff that waits for a restart (hw_keys + drives; protection applies at once)
      pending  hw_keys / drive keys with a queued pending value
    """
    out = []
    for t in targets:
        cfg = _vm_read(reads, t['vmid'], 'config')
        pend = _vm_read(reads, t['vmid'], 'pending')
        cpu_type = re.sub('^cputype=', '', str(cfg.get('cpu', 'kvm64')).split(',')[0])
        cur = {'cores': _to_int(cfg.get('cores', 1)), 'sockets': _to_int(cfg.get('sockets', 1)),
               'memory': _to_int(cfg.get('memory', 0)), 'cpu': cpu_type, 'protection': _to_int(cfg.get('protection', 0))}
        diff = {k: v for k, v in t['want'].items() if cur[k] != v}
        pending = [it['key'] for it in pend
                   if (it['key'] in hw_keys or re.match(disk_re, it['key'])) and 'pending' in it]
        for k, v in cfg.items():
            if not re.match(disk_re, k) or 'media=cdrom' in str(v):
                continue
            queued = [it['pending'] for it in pend if it.get('key') == k and 'pending' in it]
            drive = queued[0] if queued else v
            if _missing_flags(drive, disk_flags):
                parts = str(drive).split(',')
                strip = '^(' + '|'.join(disk_flags.keys()) + ')='
                keep = [p for p in parts[1:] if not re.match(strip, p)]
                diff[k] = ','.join([parts[0]] + keep + _drive_flags(disk_flags))
        hw_diff = {k: v for k, v in diff.items() if k in hw_keys or re.match(disk_re, k)}
        out.append(dict(t, cur=cur, diff=diff, hw_diff=hw_diff, pending=pending))
    return out


def vm_disk_flag_report(targets, reads, disk_flags, disk_re=DISK_RE):
    """One row per non-cdrom drive of each target VM (task "Compute disk flag drift").

    Same inputs as vm_hardware_plan (only the config reads are used). Returns
    [{vmid, name, disk, volume, missing: ['flag=value', ...]}] from the live config (not the pending value).
    """
    out = []
    for t in targets:
        cfg = _vm_read(reads, t['vmid'], 'config')
        for k, v in cfg.items():
            if not re.match(disk_re, k) or 'media=cdrom' in str(v):
                continue
            missing = ['%s=%s' % (fk, disk_flags[fk]) for fk in _missing_flags(v, disk_flags)]
            out.append({'vmid': t['vmid'], 'name': t['name'], 'disk': k, 'volume': str(v).split(',')[0],
                        'missing': missing})
    return out


def vm_hardware_left(plan, apply, restart, restart_list, inventory_hosts, disk_re, disk_flags):
    """What still differs after this run, per VM (task "Work out the VM drift left after this run").

    plan            -- vm_hardware_plan output
    apply, restart  -- hw_apply | bool, hw_restart | bool
    restart_list    -- the VMs restarted this run (dicts with vmid); only counted when apply and restart
    inventory_hosts -- groups['all']; the VM's inventory host is the first whose short name is its vmname

    Report only = all drift + pending; apply = the restart-only part + pending; restarted = nothing. Apply on a VM that
    is off = nothing either: Proxmox writes its settings at once, there is no restart to wait for.
    Returns each plan entry plus left (keys, unique), lines (one readable line per key) and host.
    """
    restarted = [r['vmid'] for r in restart_list] if apply and restart else []
    flags = _drive_flags(disk_flags)
    out = []
    for p in plan:
        if p['vmid'] in restarted or (apply and p['status'] == 'stopped'):
            left = []
        elif apply:
            left = list(p['hw_diff'].keys()) + p['pending']
        else:
            left = list(p['diff'].keys()) + p['pending']
        pattern = '^' + str(p['vmname']) + '([.]|$)'
        host = next((h for h in inventory_hosts if re.match(pattern, h)), p['vmname'])
        lines = []
        for k in _unique(left):
            later = ' (written, applies at the next restart)' if apply or k in p['pending'] else ''
            if re.match(disk_re, k):
                lines.append(k + ': needs ' + ', '.join(flags) + later)
            elif k in p['want']:
                lines.append('%s: %s -> %s%s' % (k, p['cur'][k], p['want'][k], later))
            else:
                lines.append(k + ': change waits for a restart')
        out.append(dict(p, left=_unique(left), lines=lines, host=host))
    return out


def _options(value):
    """{'virtio': '<mac>', 'bridge': 'vmbr0', ...} from a net0 / drive string; a part without '=' is left out."""
    return dict(part.split('=', 1) for part in str(value or '').split(',') if '=' in part)


def _size_gb(value):
    """GiB of a Proxmox drive size ('64G', '3584M', '1T'), or None when it has none."""
    m = re.match(r'^([0-9.]+)([KMGT])$', str(value or ''))
    return float(m.group(1)) * {'K': 1 / 1048576, 'M': 1 / 1024, 'G': 1, 'T': 1024}[m.group(2)] if m else None


def _qemu_args(d):
    """The args option tasks/vm/provision_vm.yaml writes: pve_args, plus -vnc when vnc_display is set."""
    vnc = '-vnc 0.0.0.0:%s' % d['vnc_display'] if 'vnc_display' in d else ''
    return ' '.join(part for part in (str(d.get('pve_args') or ''), vnc) if part)


def vm_build_only_drift(left, vm_definitions, reads, bridge, storage, ha_vmids):
    """Adds the settings only a build writes to the drift list (remediation #56). Report only: hw_apply never
    writes them, because each is either a move, a grow-only resize or a change of the guest's network identity.

    left           -- vm_hardware_left output; entries with no vm_definitions entry (PDM) get no extra check
    reads          -- the config reads of vm_hardware_plan
    bridge/storage -- pve_bridge / pve_storage, the build's defaults
    ha_vmids       -- VMIDs of HA guests: HA may run them on any node, so their node is not compared

    Compared: onboot and cpuunits when the definition sets them (like the CPU type); net0's MAC when set, its bridge
    and VLAN tag; QEMU args; the storage and size of the boot disk scsi0; the node of a non-HA guest unless
    pve_target_node is empty or 'auto'. Each difference adds a key to ``left`` and a line to ``lines``.
    Every entry also gets ``apply_helps``: True when some of its drift is what hw_apply / a restart fixes.
    """
    out = []
    for p in left:
        p = dict(p, apply_helps=bool(p['left']))
        d = vm_definitions.get(p['name'])
        if not isinstance(d, Mapping):
            out.append(p)
            continue
        cfg = _vm_read(reads, p['vmid'], 'config')
        found = []                                                     # (key, live, wanted)
        if 'vm_onboot' in d:
            found.append(('onboot', _to_int(cfg.get('onboot', 0)), 1 if _to_bool(d['vm_onboot']) else 0))
        if 'vm_cpu_units' in d:
            found.append(('cpuunits', _to_int(cfg.get('cpuunits', 100)), _to_int(d['vm_cpu_units'])))
        net = _options(cfg.get('net0'))
        if d.get('vm_mac'):
            macs = [v.upper() for v in net.values() if re.match('^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$', v)]
            found.append(('net0 MAC', macs[0] if macs else 'none', str(d['vm_mac']).upper()))
        found.append(('net0 bridge', net.get('bridge', 'none'), str(bridge)))
        found.append(('net0 VLAN', net.get('tag', 'none'), str(d.get('vm_vlan_tag') or 'none')))
        found.append(('args', str(cfg.get('args') or 'none').strip(), _qemu_args(d) or 'none'))
        if 'scsi0' in cfg:
            disk = str(cfg['scsi0'])
            found.append(('scsi0 storage', disk.split(':', 1)[0], str(d.get('pve_storage') or storage)))
            size = _size_gb(_options(disk).get('size'))
            if 'vm_disk_gb' in d and size is not None:
                found.append(('scsi0 size', '%g GB' % size, '%g GB' % float(d['vm_disk_gb'])))
        node = str(d.get('pve_target_node') or 'auto')
        if node != 'auto' and str(p['vmid']) not in [str(v) for v in ha_vmids]:
            found.append(('node', p['node'], node))
        drift = [f for f in found if f[1] != f[2]]
        out.append(dict(p, left=p['left'] + [k for k, _, _ in drift],
                        lines=p['lines'] + ['%s: %s, definition says %s (not written by hw_apply)' % f for f in drift]))
    return out


# ── maintain_vm_hardware.yaml: LXC guests ───────────────────────────────────────


def _result_data(results, match, default):
    """``(results | selectattr(...) | first).json.data | default(default)``."""
    for r in results:
        if match(r):
            json = r.get('json')
            if isinstance(json, Mapping) and 'data' in json:
                return json['data']
            return default
    return default


def _kv(value):
    out = {}
    for kv in str(value).split(','):
        if '=' in kv:
            out[kv.split('=')[0]] = kv.split('=', 1)[1]
    return out


def _lxc_spec_drift(spec, cfg, apply_keys, net_keys, drift, fix):
    for k, want in spec.items():
        if k == 'vmid':
            continue
        have = str(cfg.get(k, ''))
        if k == 'rootfs':
            wparts = str(want).split(':')
            ws = wparts[0]
            wsize = re.sub('[^0-9]', '', wparts[1] if len(wparts) > 1 else '')
            hs = have.split(':')[0]
            m = re.search('size=([0-9]+)G', have)
            hsize = m.group(1) if m else ''
            if ws != hs or wsize != hsize:
                drift.append('rootfs: %s %sG -> %s %sG' % (hs, hsize or '?', ws, wsize))
        elif re.match('^net[0-9]+$', k):
            wd, hd = _kv(want), _kv(have)
            for nk in net_keys:
                if str(wd.get(nk, '')).lower() != str(hd.get(nk, '')).lower():
                    drift.append('%s.%s: %s -> %s' % (k, nk, hd.get(nk, '(unset)'), wd.get(nk, '(unset)')))
        elif have != str(want):
            drift.append('%s: %s -> %s' % (k, have or '(unset)', want))
            if k in apply_keys:
                fix[k] = str(want)


def _lxc_backup_drift(t, jobs, drift):
    backup = t['backup']
    pattern = '(^|,)' + str(t['vmid']) + '(,|$)'
    covering = [j for j in jobs if 'vmid' in j and re.search(pattern, str(j['vmid']))]
    if not covering:
        drift.append('backup: no vzdump job covers CT %s (want %s to %s; run the build)'
                     % (t['vmid'], backup['schedule'], backup['storage']))
        return
    good = [j for j in covering
            if j.get('schedule', _UNDEF) == backup['schedule'] and j.get('storage', _UNDEF) == backup['storage']
            and 'enabled' in j and j['enabled'] == 1]
    if not good:
        drift.append('backup: job %s is %s to %s, enabled %s (want %s to %s, enabled)' % (
            ','.join(str(j['id']) for j in covering),
            ','.join(str(j['schedule']) for j in covering),
            ','.join(str(j['storage']) for j in covering),
            ','.join(str(j.get('enabled', '?')) for j in covering),
            backup['schedule'], backup['storage']))


def _lxc_firewall_drift(t, fw_results, rule_keys, drift):
    fw = t['fw']
    mine = [r for r in fw_results if r['item'][0]['name'] == t['name']]

    def part(key, default):
        return _result_data(mine, lambda r: r['item'][1]['key'] == key, default)

    fct, frules, fdc, fnode = part('ct', {}), part('rules', []), part('dc', {}), part('node', {})
    for ok in ('enable', 'policy_in', 'policy_out'):
        hv = str(fct.get(ok, '0' if ok == 'enable' else '(unset)'))
        if hv.lower() != str(fw[ok]).lower():
            drift.append('firewall.%s: %s -> %s' % (ok, hv, fw[ok]))
    if _to_int(fw['enable']) == 1 and _to_int(fdc.get('enable', 0)) != 1:
        drift.append('firewall: the datacenter firewall on %s is off, so the CT rules are not enforced' % t['node'])
    if _to_int(fnode.get('enable', 1)) != 0 and _to_int(fdc.get('enable', 0)) == 1:
        drift.append('firewall: the node firewall on %s is on (the build keeps it off; it filters Sentinel itself)'
                     % t['node'])
    want_rules = [' '.join(str(r.get(k, '')).lower() for k in rule_keys) for r in fw['rules']]
    have_rules = [' '.join(str(r.get(k, '')).lower() for k in rule_keys)
                  + ('' if _to_int(r.get('enable', 1)) == 1 else ' (disabled)')
                  for r in sorted(frules, key=lambda r: r['pos'])]
    if want_rules != have_rules:
        drift.append('firewall.rules: live [%s] -> want [%s]' % (' | '.join(have_rules) or 'none', ' | '.join(want_rules)))


def lxc_config_plan(targets, cfg_results, job_results, fw_results, apply_keys, net_keys, fw_rule_keys):
    """Live ``pct config`` (+ backup job + firewall) vs the spec, per CT (task "Compute drift", LXC play).

    targets     -- _lxc_targets: [{name, node, vmid, spec, fw, backup, host, base, auth}]
    cfg_results -- results of the config GET loop over targets ([{item: target, json: {data: config}}])
    job_results -- results of the /cluster/backup GET loop over targets (json.data = vzdump jobs)
    fw_results  -- results of the firewall GET loop over targets x [ct, rules, dc, node]
                   ([{item: [target, {key, path}], json: {data}}])
    apply_keys  -- spec keys written with hw_apply (_lxc_apply_keys)
    net_keys    -- netN keys compared (_lxc_net_keys); fw_rule_keys -- rule fields compared (_lxc_fw_rule_keys)

    Spec rules: rootfs '<storage>:<GB>' vs live '<storage>:...,size=<N>G'; netN key by key, case-insensitive;
    everything else as strings. Returns [{name, host, node, vmid, base, auth, drift: [line], fix: {key: value}}].
    """
    out = []
    for t in targets:
        cfg = _first((r for r in cfg_results if r['item']['name'] == t['name']), 'config of ' + t['name'])['json']['data']
        jobs = _result_data(job_results, lambda r, n=t['name']: r['item']['name'] == n, [])
        drift, fix = [], {}
        _lxc_spec_drift(t['spec'], cfg, apply_keys, net_keys, drift, fix)
        if t['backup']:
            _lxc_backup_drift(t, jobs, drift)
        if t['fw']:
            _lxc_firewall_drift(t, fw_results, fw_rule_keys, drift)
        out.append({'name': t['name'], 'host': t['host'], 'node': t['node'], 'vmid': t['vmid'], 'base': t['base'],
                    'auth': t['auth'], 'drift': drift, 'fix': fix})
    return out


def lxc_config_left(plan, apply):
    """Drift still left after this run (task "Work out the drift left after this run", LXC play).

    plan -- lxc_config_plan output; apply -- hw_apply | bool (the fix keys were written, so their lines go).
    Returns each plan entry plus left: the drift lines not starting with a written key.
    """
    out = []
    for p in plan:
        written = list(p['fix'].keys()) if apply else []
        pattern = '^(' + ('|'.join(written) or '-') + '):'
        out.append(dict(p, left=[d for d in p['drift'] if not re.match(pattern, d)]))
    return out


# ── maintain_vm_hardware.yaml: alert on change (tasks/pve/drift_alerts.yaml) ────


def drift_alert_plan(current, previous, prefix, always=False):
    """Which drift to send to Discord, which to record only, and what recovered (task "Decide what to alert").

    current  -- this run's items: dicts with host and alert_text (the Discord drift text; '' when nothing differs)
    previous -- the last run's state per host: [{hostname, status, fields}] = the latest maintenance row of the job
                and the fields of the latest alert_log row for it (the text notify.yaml recorded for its alert)
    prefix   -- what notify.yaml puts before the drift text in alert_log.fields ("<field name>: ")
    always   -- send every drifting item, changed or not (-e vm_hw_alert=always)

    Returns each current item plus action:
      alert      drifting, and new (last run was not warning/partial, or no state) or its drift text changed
      record     drifting exactly as last run: not re-sent, but recorded in alert_log so Needs Attention keeps the detail
      recovered  nothing differs now, the last run was warning/partial
      ok         nothing differs now or then
    The recorded fields start with prefix + alert_text, followed by " | <next field>" or nothing.
    """
    prev = {r.get('hostname'): r for r in previous or [] if isinstance(r, Mapping)}
    out = []
    for c in current:
        p = prev.get(c['host']) or {}
        was_open = str(p.get('status') or '') in ('warning', 'partial')
        if c['alert_text']:
            key = prefix + c['alert_text']
            fields = str(p.get('fields') or '')
            same = was_open and (fields == key or fields.startswith(key + ' | '))
            action = 'record' if same and not _to_bool(always) else 'alert'
        else:
            action = 'recovered' if was_open else 'ok'
        out.append(dict(c, action=action))
    return out


# ── maintain_pve.yaml: resource pool sync (Play 3) ─────────────────────────────

# A net0 with any VLAN tag; an untagged VM is production or hosted (by VMID range)
_ANY_TAG_RE = re.compile(r'(?:^|,)tag=\d+(?:,|$)')

POOLS = ('production', 'hosted', 'public_hosted', 'test')


def _net0(result):
    """``result.json.data.net0`` as text, or None when it is not defined (no json, no data, no net0)."""
    json = result.get('json')
    data = json.get('data') if isinstance(json, Mapping) else None
    if not isinstance(data, Mapping) or 'net0' not in data:
        return None
    return str(data['net0'])


def pve_pool_vmids(vm_config_results, exclude_vmids, hosted_min, hosted_max, public_hosted_vlan, test_vlan):
    """The VMIDs each pool should hold, from the VMs' net0 VLAN tag and VMID (task "Derive pool memberships").

    vm_config_results  -- _vm_configs.results: one GET /nodes/<node>/qemu/<vmid>/config per VM (item = the VM)
    exclude_vmids      -- pve_pool_exclude_vmids: never put in production or hosted
    hosted_min/max     -- pve_pool_hosted_vmid_min/max: untagged VMs in this range are hosted, the rest production
    public_hosted_vlan -- net0 tag of public_hosted VMs
    test_vlan          -- net0 tag of test VMs

    Failed config reads and VMs without net0 are left out. Returns {production, hosted, public_hosted, test},
    each a sorted list of int VMIDs. (The Jinja it replaced built production/hosted with Ansible's set-based
    ``difference``, so their order was undefined; the PUT and the report do not depend on it.)
    """
    tagged = {'public_hosted': re.compile('(?:^|,)tag=' + str(public_hosted_vlan) + '(?:,|$)'),
              'test': re.compile('(?:^|,)tag=' + str(test_vlan) + '(?:,|$)')}
    out = {name: [] for name in POOLS}
    untagged = set()
    for r in vm_config_results:
        if operator.eq(r['failed'], True):     # every loop result has failed (an item without it was an error)
            continue
        net0 = _net0(r)
        if net0 is None:
            continue
        vmid = _to_int(r['item']['vmid'])
        if not _ANY_TAG_RE.search(net0):
            untagged.add(vmid)
        for name, tag_re in tagged.items():
            if tag_re.search(net0):
                out[name].append(vmid)
    untagged -= {_to_int(v) for v in exclude_vmids}
    out['hosted'] = [v for v in untagged if hosted_min <= v <= hosted_max]
    out['production'] = [v for v in untagged if v < hosted_min] + [v for v in untagged if v > hosted_max]
    return {name: sorted(vmids) for name, vmids in out.items()}


def pve_pool_new_vmids(pool_vmids, pool_results):
    """The VMIDs to add to each pool: wanted and not yet a member (task "Compute pool membership diffs").

    pool_vmids   -- pve_pool_vmids' result {pool: [vmid]}
    pool_results -- {pool: the registered GET /pools/<poolid> result}; no json.data.members = no members

    Returns {pool: sorted [vmid]} for the pools in pool_vmids (only qemu members count, as ints).
    """
    out = {}
    for name, wanted in pool_vmids.items():
        json = pool_results[name].get('json')
        data = json.get('data') if isinstance(json, Mapping) else None
        members = data.get('members', []) if isinstance(data, Mapping) else []
        have = {_to_int(m.get('vmid', _UNDEF)) for m in members if m.get('type') == 'qemu'}
        out[name] = sorted(set(wanted) - have)
    return out


# ── tasks/pve/pve_ha.yaml ───────────────────────────────────────────────────────

_HA_KEYS = ('max_relocate', 'max_restart', 'failback', 'auto-rebalance')


def _jinja_sort_key(value):
    return value.lower() if isinstance(value, str) else value


def ha_resource_plan(ha_resources, current):
    """Create / set / ok / delete plan for the HA resources.

    ha_resources -- derived from the hosts.yaml ha blocks [{vmid, name, state, max_relocate, max_restart, failback, auto-rebalance}]
    current      -- {sid: live resource dict} ('vm:<vmid>' sids)

    Returns [{sid, name, action: create|set|ok|delete, changes}] in definition order, then one delete per live
    sid that is not defined (sorted). Values compare as strings; state defaults to 'started'.
    """
    out, wanted = [], []
    for r in ha_resources:
        sid = 'vm:%s' % r['vmid']
        wanted.append(sid)
        want = {'state': r.get('state', 'started')}
        for k in _HA_KEYS:
            if k in r:
                want[k] = r[k]
        cur = current.get(sid)
        if cur is None:
            out.append({'sid': sid, 'name': r.get('name', ''), 'action': 'create', 'changes': want})
        else:
            diff = {k: v for k, v in want.items() if str(cur.get(k)) != str(v)}
            out.append({'sid': sid, 'name': r.get('name', ''), 'action': 'set' if diff else 'ok', 'changes': diff})
    for sid in sorted(current.keys(), key=_jinja_sort_key):
        if sid not in wanted:
            out.append({'sid': sid, 'name': '', 'action': 'delete', 'changes': {}})
    return out


def _settings(values):
    return ', '.join('%s %s' % kv for kv in values.items())


def pve_ha_plan(ha_resources, reads, options, prune=False):
    """What differs between the cluster's HA settings and the definitions, and the pvesh calls that put it right.

    ha_resources -- see ha_resource_plan
    reads        -- the JSON of `pvesh get`: {resources: /cluster/ha/resources, options: /cluster/options,
                    guests: /cluster/resources --type vm}
    options      -- {ha: {...}, crs: {...}}: the wanted keys of these two datacenter options; other live keys stay
    prune        -- also plan the removal of HA entries that are not in the definitions

    Returns {in_sync, findings: [text], actions: [{label, argv}]}. A defined guest that the cluster does not have is
    a finding without an action.
    """
    live = {r['sid']: r for r in reads['resources']}
    guests = {str(g['vmid']): g.get('name', '') for g in reads['guests'] if 'vmid' in g}
    findings, actions = [], []

    def act(label, *argv):
        actions.append({'label': label, 'argv': ['pvesh'] + [str(a) for a in argv]})

    for p in ha_resource_plan(ha_resources, live):
        vmid = p['sid'].split(':')[-1]
        who = '%s (%s)' % (p['name'] or guests.get(vmid) or 'unknown guest', p['sid'])
        flags = [a for k, v in p['changes'].items() for a in ('--%s' % k, v)]
        if p['action'] == 'create' and vmid not in guests:
            findings.append('%s: has an ha block in hosts.yaml, but the cluster has no such guest' % who)
        elif p['action'] == 'create':
            findings.append('%s: not under HA (want %s)' % (who, _settings(p['changes'])))
            act('put %s under HA' % who, 'create', '/cluster/ha/resources', '--sid', p['sid'], *flags)
        elif p['action'] == 'set':
            was = {k: live[p['sid']].get(k, 'not set') for k in p['changes']}
            findings.append('%s: %s (want %s)' % (who, _settings(was), _settings(p['changes'])))
            act('set %s to %s' % (who, _settings(p['changes'])), 'set', '/cluster/ha/resources/%s' % p['sid'], *flags)
        elif p['action'] == 'delete':
            findings.append('%s: under HA, but without an ha block in hosts.yaml%s'
                            % (who, '' if prune else ' (removed only with ha_prune=true)'))
            if prune:
                act('take %s out of HA' % who, 'delete', '/cluster/ha/resources/%s' % p['sid'])

    for name, wanted in options.items():
        now = reads['options'].get(name) or {}
        diff = {k: v for k, v in wanted.items() if str(now.get(k)) != str(v)}
        if diff:
            was = {k: now.get(k, 'not set') for k in diff}
            findings.append('cluster option %s: %s (want %s)' % (name, _settings(was), _settings(diff)))
            # pvesh replaces the whole option: write the live keys back with the wanted ones over them
            act('set cluster option %s to %s' % (name, _settings(diff)), 'set', '/cluster/options', '--%s' % name,
                ','.join('%s=%s' % kv for kv in dict(now, **wanted).items()))
    return {'in_sync': not findings, 'findings': findings, 'actions': actions}


class FilterModule(object):
    def filters(self):
        return {
            'vm_hardware_targets': vm_hardware_targets,
            'vm_hardware_plan': vm_hardware_plan,
            'vm_disk_flag_report': vm_disk_flag_report,
            'vm_hardware_left': vm_hardware_left,
            'vm_build_only_drift': vm_build_only_drift,
            'lxc_config_plan': lxc_config_plan,
            'lxc_config_left': lxc_config_left,
            'drift_alert_plan': drift_alert_plan,
            'pve_ha_plan': pve_ha_plan,
            'pve_pool_vmids': pve_pool_vmids,
            'pve_pool_new_vmids': pve_pool_new_vmids,
        }

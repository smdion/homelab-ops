"""Hardware resilience filters: parse the probe, plan what a bare-metal host needs, and build its health rows.

New logic (unit-tested in tests/filter_plugins/test_hardware_resilience.py; the probe and the task files are run
against a scratch root in tests/tasks/test_hardware_resilience_tasks.py). Settings: group_vars/all/70_hardware_resilience.yaml.

  probe  tasks/host/hardware_resilience_probe.yaml prints key=value and |-separated lines; hw_resilience_parse
         reads them (state check_error unless the probe exited 0 and printed its "end" line)
  plan   hw_resilience_plan: is the host bare metal, which platform path applies (pve | systemd | report only),
         which watchdog driver to use, what is already active, what an apply would write (actions), what waits for a
         reboot (pending), and the crash records present
  health hw_resilience_health: the maintain_health CHECK 38 rows. hardware_resilience is a warning exactly when
         the playbook has something to do or a reboot is pending (never for what no apply can fix, such as a board
         without a hardware watchdog); crash_records is critical while a record is not acknowledged

Usage (Ansible):
    {{ _hwr_probe_raw | hw_resilience_parse }}
    {{ _hwr_probe | hw_resilience_plan(hw_resilience_settings) }}
    {{ _hwr_plan | hw_resilience_health }}
"""

import re
from collections.abc import Mapping
from datetime import datetime, timezone

# systemctl is-enabled answers that mean the unit runs at boot
_ENABLED = ('enabled', 'enabled-runtime', 'static', 'alias')
# WDIOF_CARDRESET (linux/watchdog.h): the last reboot was caused by this watchdog
_CARDRESET = 0x20
_APPLY_PLATFORMS = ('pve', 'systemd')


def _int(value, default=0):
    try:
        return int(str(value).strip(), 0)
    except (TypeError, ValueError):
        return default


def _utc(epoch):
    """'2026-12-19 17:41 UTC' for an epoch (a stable item text: no seconds, always UTC)."""
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')


def hw_resilience_parse(result):
    """Parse the probe's registered shell result (or its stdout text) into a dict."""
    if isinstance(result, Mapping):
        lines = result.get('stdout_lines')
        if lines is None:
            lines = str(result.get('stdout', '')).splitlines()
        rc = result.get('rc', 1)
        err = str(result.get('stderr', '') or '').strip()
    else:
        lines, rc, err = str(result or '').splitlines(), 0, ''
    lines = [line.rstrip('\r') for line in lines if line.strip()]
    out = {'state': 'ok', 'error': '', 'facts': {}, 'watchdogs': [], 'modules': [], 'sysctl': {}, 'sysctl_file': {},
           'pstore': [], 'archived': [], 'acks': [], 'unusable': [], 'boots': []}
    if rc != 0 or not lines or lines[-1].strip() != 'end':
        tail = err or (lines[-1] if lines else 'no output')
        out.update(state='check_error', error=('probe exit %s: %s' % (rc, tail))[:200])
        return out
    for line in lines[:-1]:
        if '|' in line:
            kind, _, rest = line.partition('|')
            parts = rest.split('|')
            if kind == 'wd' and len(parts) >= 6:
                out['watchdogs'].append({'name': parts[0], 'identity': parts[1].strip(), 'state': parts[2],
                                         'bootstatus': _int(parts[3]), 'timeout': parts[4], 'module': parts[5]})
            elif kind == 'mod' and len(parts) >= 5:
                out['modules'].append({'module': parts[0], 'shipped': parts[1] == '1', 'loaded': parts[2] == '1',
                                       'blacklisted': parts[3] == '1', 'hardware': parts[4] == '1'})
            elif kind == 'sysctl' and len(parts) >= 2:
                out['sysctl'][parts[0]] = parts[1].strip()
            elif kind == 'sysctlfile' and len(parts) >= 2:
                out['sysctl_file'][parts[0]] = parts[1].strip()
            elif kind in ('pstore', 'archived', 'unusable') and parts[0]:
                out[kind].append(parts[0])
            elif kind == 'ack' and parts[0]:
                out['acks'].append(parts[0])
            elif kind == 'boot' and len(parts) >= 3 and parts[0]:
                out['boots'].append({'boot_id': parts[0], 'ended': _int(parts[1]), 'clean': parts[2] == '1'})
        elif '=' in line:
            key, _, value = line.partition('=')
            out['facts'][key.strip()] = value.strip()
    return out


def _is_software(identity, software):
    ident = (identity or '').strip().lower()
    return ident == '' or ident in [str(s).strip().lower() for s in software or ()]


def hw_resilience_plan(probe, settings=None):
    """What the host needs. settings (hw_resilience_plan_settings): software_identities, sysctls ({key: value}),
    pstore_module, sysctl_file, unit, state_dir."""
    settings = settings or {}
    facts = probe.get('facts', {})
    virt = facts.get('virt', '') or 'unknown'
    platform = facts.get('platform', 'other')
    plan = {'state': probe.get('state', 'check_error'), 'error': probe.get('error', ''), 'virt': virt,
            'platform': platform, 'applicable': False, 'mode': 'skip', 'actions': [], 'pending': [], 'notes': [],
            'records': [], 'text': {'pstore': [], 'archived': [], 'boots': [], 'epoch': 0},
            'watchdog': {}, 'pstore': {}, 'sysctl': {}, 'summary': ''}
    if plan['state'] != 'ok':
        plan['summary'] = 'check_error'
        return plan
    if virt != 'none':
        plan['summary'] = 'not applicable (%s)' % virt
        return plan
    plan['applicable'] = True
    plan['mode'] = 'apply' if platform in _APPLY_PLATFORMS else 'report_only'
    actions, pending, notes = plan['actions'], plan['pending'], plan['notes']
    software = settings.get('software_identities', ['Software Watchdog'])

    # ── Watchdog ──
    devices = probe.get('watchdogs', [])
    hw_devices = [d for d in devices if not _is_software(d['identity'], software)]
    unusable = set(probe.get('unusable', []))
    mods = probe.get('modules', [])
    candidates = [m for m in mods if m['hardware'] and m['shipped'] and m['module'] not in unusable]
    for m in mods:
        if m['hardware'] and m['module'] in unusable:
            notes.append('watchdog: %s hardware found but the driver did not register a device when loaded (disabled '
                         'in firmware?); delete %s/watchdog-unusable-%s to retry'
                         % (m['module'], settings.get('state_dir', '/var/lib/hardware-resilience'), m['module']))
        elif m['hardware'] and not m['shipped']:
            notes.append('watchdog: %s hardware found but this kernel does not ship the module' % m['module'])
    registered = hw_devices[0] if hw_devices else None
    module, source = '', ''
    if registered and registered['module']:
        module, source = registered['module'], 'registered'
    elif candidates:
        module, source = candidates[0]['module'], 'candidate'
    mod_info = next((m for m in mods if m['module'] == module), {})
    wd0 = next((d for d in devices if d['name'] == 'watchdog0'), None)
    wd0_hw = wd0 is not None and not _is_software(wd0['identity'], software)
    wd = {'status': '', 'module': module, 'source': source, 'device': registered['name'] if registered else '',
          'identity': registered['identity'] if registered else '', 'blacklisted': mod_info.get('blacklisted', False),
          'loaded': mod_info.get('loaded', bool(registered)), 'write_pve': False, 'write_unit': False,
          'write_dropin': False, 'load_now': False}
    if module and source == 'candidate' and not wd['loaded']:
        wd['load_now'] = True        # apply loads it once to prove a device registers (nothing opens it)
    if registered and not registered['module'] and not candidates:
        notes.append('watchdog: %s (%s) is registered but its driver module is unknown (a Proxmox node needs it '
                     'for WATCHDOG_MODULE: set it by hand)' % (registered['name'], registered['identity']))
    if wd['blacklisted']:
        notes.append('watchdog: %s is blacklisted by the kernel package (expected): it is loaded by name, which a '
                     'blacklist does not block' % module)

    if platform == 'pve':
        pve_module = facts.get('pve_module', '')
        wdmux = facts.get('wdmux', '')
        if wdmux != 'active':
            notes.append('watchdog: watchdog-mux is %s, so nothing feeds /dev/watchdog' % (wdmux or 'unknown'))
        if wd0_hw and wdmux == 'active':
            wd.update(status='active', module=wd0['module'] or module, device='watchdog0', identity=wd0['identity'])
        elif not module:
            wd['status'] = 'unknown_driver' if registered else 'unavailable'
        elif pve_module == module:
            wd['status'] = 'pending_reboot'
            pending.append('reboot pending: hardware watchdog %s (watchdog-mux loads it at boot)' % module)
        else:
            wd.update(status='needs_config', write_pve=True)
            actions.append('watchdog: set WATCHDOG_MODULE=%s' % module)
            if pve_module:
                notes.append('watchdog: WATCHDOG_MODULE is %s today' % pve_module)
    elif platform == 'systemd':
        runtime = facts.get('sd_runtime_wd', '')
        runtime_on = runtime not in ('', '0', 'off', 'infinity')
        if facts.get('wd_daemon') == 'active':
            wd['status'] = 'conflict'
            notes.append('watchdog: watchdog.service (the watchdog daemon) owns the device; left alone')
        elif wd0_hw and runtime_on and wd0['state'] in ('active', 'unknown'):
            wd.update(status='active', module=wd0['module'] or module, device='watchdog0', identity=wd0['identity'])
        elif not module and not registered:
            wd['status'] = 'unavailable'
        else:
            # A registered device whose driver is unknown already loads by itself: only the drop-in is needed.
            wd['write_unit'] = bool(module) and (facts.get('load_unit') not in _ENABLED
                                                 or facts.get('unit_module') != module)
            wd['write_dropin'] = facts.get('dropin') != '1'
            if wd['write_unit']:
                actions.append('watchdog: load %s at boot (%s)' % (module, settings.get('unit', 'oneshot unit')))
            if wd['write_dropin']:
                actions.append('watchdog: set systemd RuntimeWatchdogSec')
            if wd['write_unit'] or wd['write_dropin']:
                wd['status'] = 'needs_config'
            else:
                wd['status'] = 'pending_reboot'
                pending.append('reboot pending: hardware watchdog %s (systemd opens it at boot)'
                               % (module or wd['identity']))
    else:
        wd['status'] = 'report_only'
        notes.append('watchdog: %s' % ('hardware watchdog %s available' % module if module
                                       else 'no hardware watchdog found'))
    if wd['status'] == 'unavailable':
        notes.append('watchdog: no usable hardware watchdog on this host (only software ones): nothing to configure')
    plan['watchdog'] = wd

    # ── Crash capture: pstore ──
    backend = facts.get('pstore_backend', '')
    if backend in ('(null)', 'none'):
        backend = ''
    efi = facts.get('efi') == '1'
    ps = {'backend': backend, 'load_module': False, 'enable_unit': False}
    pstore_module = settings.get('pstore_module', 'efi_pstore')
    if not backend:
        if efi:
            ps['load_module'] = True
            actions.append('pstore: load %s' % pstore_module)
        else:
            notes.append('pstore: no backend and not UEFI (ramoops needs a board-specific RAM region: not configured)')
    unit_state = facts.get('pstore_unit', '')
    if platform in _APPLY_PLATFORMS:
        if unit_state in ('', 'not-found', 'none'):
            notes.append('pstore: systemd-pstore.service not available: records stay in /sys/fs/pstore')
        elif unit_state not in _ENABLED:
            ps['enable_unit'] = True
            actions.append('pstore: enable systemd-pstore.service')
    plan['pstore'] = ps

    # ── Crash capture: lockup sysctls ──
    current = probe.get('sysctl', {})
    want = {}
    unsupported = []
    for key, value in (settings.get('sysctls') or {}).items():
        if current.get(key, 'absent') == 'absent':
            unsupported.append(key)
        else:
            want[key] = str(value)
    drift = sorted(k for k, v in want.items() if current.get(k) != v)
    in_file = probe.get('sysctl_file', {})
    write_file = any(in_file.get(k) != v for k, v in want.items()) or set(in_file) - set(want) != set()
    for key in drift:
        actions.append('sysctl: %s=%s' % (key, want[key]))
    if write_file:
        actions.append('sysctl: persist in %s' % settings.get('sysctl_file', 'sysctl.d'))
    for key in sorted(unsupported):
        notes.append('sysctl: this kernel has no %s (left out)' % key)
    if 'kernel.hardlockup_panic' in want and current.get('kernel.nmi_watchdog') == '0':
        notes.append('sysctl: kernel.nmi_watchdog=0, so the hard-lockup detector (and hardlockup_panic) is off')
    if current.get('kernel.hung_task_panic') == '1':
        notes.append('sysctl: kernel.hung_task_panic=1 is on (this design leaves it off; not changed)')
    plan['sysctl'] = {'want': want, 'unsupported': sorted(unsupported), 'drift': drift, 'write_file': write_file}

    # ── Crash records ──
    records = ['pstore: %s' % f for f in sorted(probe.get('pstore', []))]
    records += ['archived: %s' % f for f in sorted(probe.get('archived', []))]
    boot_id = facts.get('boot_id', '')
    if any(d['bootstatus'] & _CARDRESET for d in devices) and 'watchdog-reset-%s' % boot_id not in probe.get('acks', []):
        records.append('watchdog reset: boot %s' % boot_id)
    # A previous boot that ended without a shutdown marker in its journal (probe: boot|...|clean 0). The watchdog
    # resets a hard freeze without writing pstore, so this is the only trace of one.
    acks = set(probe.get('acks', []))
    unclean = [b for b in probe.get('boots', []) if not b['clean'] and 'unclean-boot-%s' % b['boot_id'] not in acks]
    for b in sorted(unclean, key=lambda b: b['ended']):
        records.append('unclean boot: ended %s (boot %s)' % (_utc(b['ended']), b['boot_id']))
    plan['records'] = records
    # What tasks/host/crash_text.yaml copies off the host. pstore names start with the epoch of the crash.
    pstore, archived = sorted(probe.get('pstore', [])), sorted(probe.get('archived', []))
    times = [int(m.group(0)) for m in (re.search(r'\d{10}', name) for name in pstore + archived) if m]
    plan['text'] = {'pstore': pstore, 'archived': archived, 'boots': [b['boot_id'] for b in unclean],
                    'epoch': max(times + [b['ended'] for b in unclean], default=0)}
    plan['unclean_boots'] = len(unclean)
    if facts.get('journal_persistent') == '0':
        notes.append('journal: not persistent (no /var/log/journal), so unclean boots cannot be detected')

    parts = ['watchdog %s %s' % (wd['module'] or wd['identity'] or 'none', wd['status'].replace('_', ' ')),
             'pstore %s' % (backend or 'none'),
             'lockup panic %s' % ('on' if want and not drift else 'off')]
    plan['journal_volatile'] = facts.get('journal_persistent') == '0'
    plan['summary'] = '; '.join(parts)
    return plan


def hw_resilience_health(plan, text_note=''):
    """The CHECK 38 rows: hardware_resilience (+ crash_records on bare metal). text_note: where the records' text is."""
    if plan.get('state') != 'ok':
        return [{'check_name': 'hardware_resilience', 'status': 'critical', 'value': 'check_error',
                 'detail': plan.get('error') or 'hardware resilience probe failed'}]
    if not plan.get('applicable'):
        return [{'check_name': 'hardware_resilience', 'status': 'ok', 'value': plan.get('summary', ''), 'detail': ''}]
    gaps = list(plan.get('actions', [])) + list(plan.get('pending', []))
    if plan.get('mode') != 'apply':
        row = {'status': 'ok', 'value': 'report only (%s): %s' % (plan.get('platform'), plan.get('summary', '')),
               'detail': '; '.join(gaps)}
    elif gaps:
        row = {'status': 'warning', 'value': '%d gap(s)' % len(gaps), 'detail': '; '.join(gaps)}
    else:
        row = {'status': 'ok', 'value': plan.get('summary', ''), 'detail': ''}
    if plan.get('journal_volatile'):
        row['value'] += '; unclean-boot detection off (volatile journal)'
    rows = [dict(check_name='hardware_resilience', **row)]
    records = plan.get('records', [])
    value = ('%d crash record(s)' % len(records)) if records else 'none'
    unclean = plan.get('unclean_boots', 0)
    if unclean:
        has_pstore = any(r.startswith(('pstore: ', 'archived: ')) for r in records)
        value += ', %d unclean boot(s) %s' % (
            unclean, 'with a pstore record present' if has_pstore
            else 'with no pstore record (hard freeze, watchdog reset or power loss)')
    if records and text_note:
        value += '; %s' % text_note
    rows.append({'check_name': 'crash_records', 'status': 'critical' if records else 'ok',
                 'value': value, 'detail': '; '.join(records)})
    return rows


class FilterModule(object):
    def filters(self):
        return {
            'hw_resilience_parse': hw_resilience_parse,
            'hw_resilience_plan': hw_resilience_plan,
            'hw_resilience_health': hw_resilience_health,
        }

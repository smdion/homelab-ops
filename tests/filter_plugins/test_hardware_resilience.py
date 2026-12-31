"""filter_plugins/hardware_resilience.py: parse, plan and health rows, on probe text shaped like the real probe's.

New logic (no Jinja program to compare with). The probe itself and the task files are run against a scratch root in
tests/tasks/test_hardware_resilience_tasks.py; this file covers the branches that need no filesystem.
"""

import hardware_resilience as hwr
import health
import yaml
from conftest import ROOT

CONFIG = yaml.safe_load((ROOT / 'group_vars' / 'all' / '70_hardware_resilience.yaml').read_text())
SETTINGS = {'software_identities': CONFIG['hw_resilience_software_identities'],
            'sysctls': CONFIG['hw_resilience_sysctls'], 'pstore_module': 'efi_pstore',
            'sysctl_file': CONFIG['hw_resilience_sysctl_file'], 'unit': CONFIG['hw_resilience_unit'],
            'state_dir': CONFIG['hw_resilience_state_dir']}
GOOD_SYSCTLS = ['sysctl|kernel.panic|10', 'sysctl|kernel.softlockup_panic|1', 'sysctl|kernel.hardlockup_panic|1',
                'sysctl|kernel.hung_task_panic|0', 'sysctl|kernel.nmi_watchdog|1',
                'sysctlfile|kernel.hardlockup_panic|1', 'sysctlfile|kernel.panic|10',
                'sysctlfile|kernel.softlockup_panic|1']


def probe(*lines, rc=0, end=True, **facts):
    base = {'virt': 'none', 'platform': 'systemd', 'efi': '1', 'boot_id': 'b1', 'wdmux': 'inactive',
            'wd_daemon': 'inactive', 'pstore_unit': 'enabled', 'load_unit': 'not-found', 'sd_runtime_wd': '0',
            'pve_module': '', 'unit_module': '', 'dropin': '0', 'pstore_backend': 'efi_pstore'}
    base.update(facts)
    text = ['%s=%s' % kv for kv in base.items()] + list(lines) + (['end'] if end else [])
    return hwr.hw_resilience_parse({'rc': rc, 'stdout_lines': text, 'stderr': 'boom' if rc else ''})


def plan(*lines, **facts):
    return hwr.hw_resilience_plan(probe(*lines, **facts), SETTINGS)


def test_parse_check_error():
    assert probe(rc=1)['state'] == 'check_error' and 'boom' in probe(rc=1)['error']
    assert probe(end=False)['state'] == 'check_error'
    rows = hwr.hw_resilience_health(hwr.hw_resilience_plan(probe(end=False), SETTINGS))
    assert [(r['check_name'], r['status'], r['value']) for r in rows] == [
        ('hardware_resilience', 'critical', 'check_error')]


def test_parse_lines():
    p = probe('wd|watchdog0|SP5100 TCO timer|active|32|60|sp5100_tco', 'mod|sp5100_tco|1|1|1|1', 'pstore|dmesg-1',
              'archived|123', 'ack|watchdog-reset-b1', 'unusable|iTCO_wdt', *GOOD_SYSCTLS)
    assert p['watchdogs'] == [{'name': 'watchdog0', 'identity': 'SP5100 TCO timer', 'state': 'active',
                               'bootstatus': 32, 'timeout': '60', 'module': 'sp5100_tco'}]
    assert p['modules'] == [{'module': 'sp5100_tco', 'shipped': True, 'loaded': True, 'blacklisted': True,
                             'hardware': True}]
    assert (p['pstore'], p['archived'], p['acks'], p['unusable']) == (['dmesg-1'], ['123'], ['watchdog-reset-b1'],
                                                                       ['iTCO_wdt'])
    assert p['sysctl']['kernel.panic'] == '10' and p['sysctl_file']['kernel.panic'] == '10'


def test_vm_and_container_are_not_applicable():
    for virt in ('kvm', 'lxc', 'microsoft', 'vm'):
        p = plan(virt=virt)
        assert not p['applicable'] and p['mode'] == 'skip' and p['actions'] == []
        assert hwr.hw_resilience_health(p) == [{'check_name': 'hardware_resilience', 'status': 'ok',
                                                'value': 'not applicable (%s)' % virt, 'detail': ''}]


def test_systemd_host_fully_configured_is_ok():
    p = plan('wd|watchdog0|iTCO_wdt|active|0|30|iTCO_wdt', 'mod|iTCO_wdt|1|1|1|1', *GOOD_SYSCTLS,
             sd_runtime_wd='30s', load_unit='enabled', unit_module='iTCO_wdt', dropin='1')
    assert p['watchdog']['status'] == 'active' and p['actions'] == [] and p['pending'] == []
    rows = hwr.hw_resilience_health(p)
    assert rows[0]['status'] == 'ok' and rows[0]['value'].startswith('watchdog iTCO_wdt active')
    assert rows[1] == {'check_name': 'crash_records', 'status': 'ok', 'value': 'none', 'detail': ''}


def test_watchdog_daemon_owns_the_device():
    p = plan('mod|iTCO_wdt|1|0|1|1', *GOOD_SYSCTLS, wd_daemon='active')
    assert p['watchdog']['status'] == 'conflict' and p['actions'] == []


def test_pve_watchdog_mux_down_is_not_active():
    p = plan('wd|watchdog0|SP5100 TCO timer|unknown|0|10|sp5100_tco', 'mod|sp5100_tco|1|1|1|1', *GOOD_SYSCTLS,
             platform='pve', wdmux='inactive', pve_module='sp5100_tco')
    assert p['watchdog']['status'] == 'pending_reboot'
    assert any('watchdog-mux is inactive' in n for n in p['notes'])


def test_pve_other_module_configured_is_replaced():
    p = plan('wd|watchdog0|Software Watchdog|active|0|10|', 'mod|sp5100_tco|1|0|1|1', *GOOD_SYSCTLS,
             platform='pve', wdmux='active', pve_module='softdog')
    assert p['watchdog']['write_pve'] and p['actions'] == ['watchdog: set WATCHDOG_MODULE=sp5100_tco']
    assert any('WATCHDOG_MODULE is softdog today' in n for n in p['notes'])


def test_module_order_prefers_the_first_present():
    p = plan('mod|ipmi_watchdog|1|0|1|1', 'mod|sp5100_tco|1|0|1|1', *GOOD_SYSCTLS)
    assert p['watchdog']['module'] == 'ipmi_watchdog'
    p = plan('mod|ipmi_watchdog|0|0|0|1', 'mod|sp5100_tco|1|0|1|1', 'unusable|sp5100_tco', 'mod|iTCO_wdt|1|0|1|0',
             *GOOD_SYSCTLS)
    assert p['watchdog']['status'] == 'unavailable' and p['actions'] == []
    assert any('does not ship' in n for n in p['notes']) and any('watchdog-unusable-sp5100_tco' in n for n in p['notes'])


def test_registered_hardware_with_unknown_driver():
    # systemd: it loads by itself, so only the drop-in is needed
    p = plan('wd|watchdog0|Some Vendor WDT|inactive|0|60|', *GOOD_SYSCTLS)
    assert p['watchdog']['status'] == 'needs_config' and not p['watchdog']['write_unit']
    assert p['actions'] == ['watchdog: set systemd RuntimeWatchdogSec']
    assert any('driver module is unknown' in n for n in p['notes'])
    p = plan('wd|watchdog0|Some Vendor WDT|inactive|0|60|', *GOOD_SYSCTLS, dropin='1')
    assert p['pending'] == ['reboot pending: hardware watchdog Some Vendor WDT (systemd opens it at boot)']
    # Proxmox: WATCHDOG_MODULE needs a module name: reported, no action
    p = plan('wd|watchdog0|Software Watchdog|active|0|10|', 'wd|watchdog1|Some Vendor WDT|inactive|0|60|',
             *GOOD_SYSCTLS, platform='pve', wdmux='active')
    assert p['watchdog']['status'] == 'unknown_driver' and p['actions'] == []


def test_sysctl_rules():
    p = plan('sysctl|kernel.panic|0', 'sysctl|kernel.softlockup_panic|0', 'sysctl|kernel.hardlockup_panic|absent',
             'sysctl|kernel.hung_task_panic|1', 'sysctl|kernel.nmi_watchdog|0')
    assert p['sysctl']['want'] == {'kernel.panic': '10', 'kernel.softlockup_panic': '1'}
    assert p['sysctl']['unsupported'] == ['kernel.hardlockup_panic'] and p['sysctl']['write_file']
    assert 'sysctl: kernel.panic=10' in p['actions'] and 'sysctl: kernel.softlockup_panic=1' in p['actions']
    assert any('no kernel.hardlockup_panic' in n for n in p['notes'])
    assert any('hung_task_panic=1 is on' in n for n in p['notes'])
    p = plan(*GOOD_SYSCTLS[:3], 'sysctl|kernel.nmi_watchdog|0')
    assert any('nmi_watchdog=0' in n for n in p['notes'])
    # live values right but the file is missing: still a gap (lost at the next boot)
    p = plan(*GOOD_SYSCTLS[:5])
    assert p['actions'] == ['sysctl: persist in /etc/sysctl.d/90-hardware-resilience.conf']


def test_pstore_rules():
    assert plan(*GOOD_SYSCTLS, pstore_backend='(null)')['actions'] == ['pstore: load efi_pstore']
    p = plan(*GOOD_SYSCTLS, pstore_backend='', efi='0')
    assert p['actions'] == [] and any('not UEFI' in n for n in p['notes'])
    assert plan(*GOOD_SYSCTLS, pstore_backend='erst')['pstore']['load_module'] is False
    assert plan(*GOOD_SYSCTLS, pstore_unit='disabled')['actions'] == ['pstore: enable systemd-pstore.service']
    assert plan(*GOOD_SYSCTLS, pstore_unit='static')['actions'] == []
    p = plan(*GOOD_SYSCTLS, pstore_unit='not-found')
    assert p['actions'] == [] and any('systemd-pstore.service not available' in n for n in p['notes'])


def test_unraid_is_report_only_even_with_gaps():
    p = plan('mod|sp5100_tco|1|0|0|1', 'sysctl|kernel.panic|0', platform='unraid', pstore_unit='none',
             pstore_backend='')
    assert p['mode'] == 'report_only' and p['watchdog']['status'] == 'report_only' and p['actions']
    row = hwr.hw_resilience_health(p)[0]
    assert row['status'] == 'ok' and row['value'].startswith('report only (unraid)')


def test_watchdog_reset_record_and_its_ack():
    lines = ['wd|watchdog0|iTCO_wdt|active|32|30|iTCO_wdt', *GOOD_SYSCTLS]
    assert plan(*lines)['records'] == ['watchdog reset: boot b1']
    assert plan(*lines, 'ack|watchdog-reset-b1')['records'] == []
    assert plan(*lines, 'ack|watchdog-reset-older')['records'] == ['watchdog reset: boot b1']
    assert plan('wd|watchdog0|iTCO_wdt|active|1|30|iTCO_wdt', *GOOD_SYSCTLS)['records'] == []   # OVERHEAT bit only


def test_alerts_once_per_new_gap_and_record():
    """The rows go through maintain_health's item dedupe: a new gap or record alerts, an unchanged one stays open."""
    before = hwr.hw_resilience_health(plan('wd|watchdog0|Software Watchdog|active|0|10|', 'mod|sp5100_tco|1|0|1|1',
                                           *GOOD_SYSCTLS, platform='pve', wdmux='active'))
    prev = [{'hostname': 'h', 'check_name': r['check_name'], 'check_status': r['status'], 'check_value': r['value'],
             'check_detail': r['detail']} for r in before if r['status'] != 'ok']
    same = health.health_alert_plan(before, prev, 'h')
    assert [r['action'] for r in same] == ['open', 'ok']
    after = hwr.hw_resilience_health(plan('wd|watchdog0|Software Watchdog|active|0|10|',
                                          'wd|watchdog1|SP5100 TCO timer|inactive|0|60|sp5100_tco',
                                          'mod|sp5100_tco|1|1|1|1', 'pstore|dmesg-1', *GOOD_SYSCTLS, platform='pve',
                                          wdmux='active', pve_module='sp5100_tco'))
    res = health.health_alert_plan(after, prev, 'h')
    assert res[0]['action'] == 'alert' and res[0]['new_items'] == [
        'reboot pending: hardware watchdog sp5100_tco (watchdog-mux loads it at boot)']
    assert res[1]['action'] == 'alert' and res[1]['status'] == 'critical'


# defiance 2026-12-19/20: two boots whose journal stops without a shutdown (hard freezes the SP5100 reset, no pstore),
# and the clean update reboot of 2026-12-21 (its journal ends with systemd-shutdown / "Journal stopped").
DEFIANCE_BOOTS = ['boot|a40eeced63d54a1cb747d220e1cf7605|1797702092|0',
                  'boot|351b9531e5664397bc46730dbbb73e91|1797824710|0',
                  'boot|c6e96f76f57f48f8bf65eeb88992ae5c|1797844515|1']
SP5100_ACTIVE = ['wd|watchdog0|SP5100 TCO timer|active|0|600|sp5100_tco', *GOOD_SYSCTLS]


def test_parse_boot_lines():
    p = probe(*DEFIANCE_BOOTS, journal_persistent='1')
    assert p['boots'][0] == {'boot_id': 'a40eeced63d54a1cb747d220e1cf7605', 'ended': 1797702092, 'clean': False}
    assert [b['clean'] for b in p['boots']] == [False, False, True]


def test_unclean_boots_are_crash_records():
    p = plan(*SP5100_ACTIVE, *DEFIANCE_BOOTS, platform='pve', wdmux='active', journal_persistent='1')
    assert p['records'] == ['unclean boot: ended 2026-12-19 17:41 UTC (boot a40eeced63d54a1cb747d220e1cf7605)',
                            'unclean boot: ended 2026-12-21 03:45 UTC (boot 351b9531e5664397bc46730dbbb73e91)']
    row = {r['check_name']: r for r in hwr.hw_resilience_health(p)}['crash_records']
    assert row['status'] == 'critical'
    assert row['value'] == ('2 crash record(s), 2 unclean boot(s) with no pstore record '
                            '(hard freeze, watchdog reset or power loss)')
    # one item per unclean boot in maintain_health's dedupe: a second freeze alerts again while the first is open
    first = {r['check_name']: r for r in hwr.hw_resilience_health(
        plan(*SP5100_ACTIVE, DEFIANCE_BOOTS[0], platform='pve', wdmux='active', journal_persistent='1'))}
    prev = [{'hostname': 'defiance', 'check_name': 'crash_records', 'check_status': 'critical',
             'check_value': first['crash_records']['value'], 'check_detail': first['crash_records']['detail']}]
    res = health.health_alert_plan([row], prev, 'defiance')
    assert res[0]['action'] == 'alert' and res[0]['new_items'] == [
        'unclean boot: ended 2026-12-21 03:45 UTC (boot 351b9531e5664397bc46730dbbb73e91)']
    assert health.health_alert_plan([first['crash_records']], prev, 'defiance')[0]['action'] == 'open'


def test_clean_boots_only_is_ok():
    p = plan(*SP5100_ACTIVE, 'boot|c6e96f76f57f48f8bf65eeb88992ae5c|1797844515|1', platform='pve', wdmux='active',
             journal_persistent='1')
    assert p['records'] == []
    rows = {r['check_name']: r for r in hwr.hw_resilience_health(p)}
    assert rows['crash_records'] == {'check_name': 'crash_records', 'status': 'ok', 'value': 'none', 'detail': ''}


def test_unclean_boot_acknowledged_one_at_a_time():
    p = plan(*SP5100_ACTIVE, *DEFIANCE_BOOTS, 'ack|unclean-boot-a40eeced63d54a1cb747d220e1cf7605', platform='pve',
             wdmux='active', journal_persistent='1')
    assert p['records'] == ['unclean boot: ended 2026-12-21 03:45 UTC (boot 351b9531e5664397bc46730dbbb73e91)']
    p = plan(*SP5100_ACTIVE, *DEFIANCE_BOOTS, 'ack|unclean-boot-a40eeced63d54a1cb747d220e1cf7605',
             'ack|unclean-boot-351b9531e5664397bc46730dbbb73e91', platform='pve', wdmux='active',
             journal_persistent='1')
    assert p['records'] == []


def test_unclean_boot_with_a_pstore_record_says_so():
    p = plan(*SP5100_ACTIVE, DEFIANCE_BOOTS[0], 'archived|1797702100', platform='pve', wdmux='active',
             journal_persistent='1')
    row = {r['check_name']: r for r in hwr.hw_resilience_health(p)}['crash_records']
    assert row['value'] == '2 crash record(s), 1 unclean boot(s) with a pstore record present'


def test_volatile_journal_is_reported():
    p = plan(*SP5100_ACTIVE, platform='pve', wdmux='active', journal_persistent='0')
    assert p['journal_volatile'] is True
    assert any('not persistent' in n for n in p['notes'])
    rows = {r['check_name']: r for r in hwr.hw_resilience_health(p)}
    assert rows['hardware_resilience']['status'] == 'ok'          # reported, not a gap: nothing to apply
    assert 'unclean-boot detection off' in rows['hardware_resilience']['value']

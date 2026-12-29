"""Hardware resilience against a scratch root: the probe under dash and bash, and the real task files in ansible-playbook.

Nothing touches the real /sys, /proc or /etc, and no real modprobe/sysctl/systemctl runs: every probed and written
path is prefixed with hw_resilience_root (HWR_ROOT), and PATH holds only stubs plus symlinks to plain tools. A stub
modprobe "registers" a watchdog in the scratch sysfs exactly when its STUB_WDID_<module> says the hardware works.

Scenarios: AMD Proxmox node (sp5100_tco, the motivating case), Intel plain Debian (iTCO_wdt), a VM, unRAID, a board
without a hardware watchdog, a board whose TCO is disabled in firmware, and a host with crash records.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIG = yaml.safe_load((ROOT / 'group_vars' / 'all' / '70_hardware_resilience.yaml').read_text())
PROBE_FILE = ROOT / 'tasks' / 'host' / 'hardware_resilience_probe.yaml'
TOOLS = ['awk', 'basename', 'cat', 'cut', 'date', 'grep', 'head', 'ln', 'mkdir', 'readlink', 'sed', 'sort', 'tail',
         'tr', 'wc']
SHELLS = [s for s in ('dash', 'bash') if shutil.which(s)]

STUBS = {
    'systemd-detect-virt': r'''#!/bin/sh
echo "${STUB_VIRT:-none}"
[ "${STUB_VIRT:-none}" = none ] && exit 1
exit 0
''',
    # Captured journalctl output per boot under $HWR_ROOT/stub_journal: list-boots, <boot_id>.short-unix,
    # <boot_id>.short. A scenario without that directory behaves like a host whose journalctl prints nothing.
    'journalctl': r'''#!/bin/sh
D="$HWR_ROOT/stub_journal"
[ -d "$D" ] || exit 1
case " $* " in *" --list-boots "*) cat "$D/list-boots"; exit 0 ;; esac
bid=""; fmt=short; n=10
while [ $# -gt 0 ]; do
  case "$1" in -b) bid=$2; shift ;; -n) n=$2; shift ;; -o) fmt=$2; shift ;; esac
  shift
done
f="$D/$bid.$fmt"
[ -f "$f" ] || exit 1
tail -n "$n" "$f"
''',
    'modinfo': r'''#!/bin/sh
field=$2; mod=$3
case " $STUB_SHIPPED " in *" $mod "*) ;; *) echo "modinfo: ERROR: Module $mod not found." >&2; exit 1 ;; esac
set -f
case "$field" in
  filename) echo "/lib/modules/test/$mod.ko" ;;
  alias) eval "v=\${STUB_ALIAS_$mod:-}"; for a in $v; do echo "$a"; done ;;
esac
exit 0
''',
    'modprobe': r'''#!/bin/sh
echo "modprobe $*" >> "$STUB_LOG"
R=$HWR_ROOT
if [ "$1" = "--showconfig" ]; then
  for m in $STUB_BLACKLIST; do echo "blacklist $m"; done
  echo "options snd slots=1"
  exit 0
fi
mod=$1
[ -d "$R/sys/module/$mod" ] && exit 0
if [ "$mod" = efi_pstore ]; then
  mkdir -p "$R/sys/module/pstore/parameters" "$R/sys/module/efi_pstore"
  echo efi_pstore > "$R/sys/module/pstore/parameters/backend"
  exit 0
fi
eval "id=\${STUB_WDID_$mod:-}"
if [ -z "$id" ]; then echo "modprobe: ERROR: could not insert $mod: No such device" >&2; exit 1; fi
n=0
while [ -e "$R/sys/class/watchdog/watchdog$n" ]; do n=$((n + 1)); done
d="$R/sys/class/watchdog/watchdog$n"
mkdir -p "$d/device/driver" "$R/sys/module/$mod"
echo "$id" > "$d/identity"; echo inactive > "$d/state"; echo 0 > "$d/bootstatus"; echo 60 > "$d/timeout"
ln -s "$R/sys/module/$mod" "$d/device/driver/module"
exit 0
''',
    'systemctl': r'''#!/bin/sh
echo "systemctl $*" >> "$STUB_LOG"
R=$HWR_ROOT
case "$1" in
  is-active)
    case " $STUB_ACTIVE " in *" $2 "*) echo active; exit 0 ;; esac
    echo inactive; exit 3 ;;
  is-enabled)
    if [ -L "$R/etc/systemd/system/sysinit.target.wants/$2" ]; then echo enabled; exit 0; fi
    case " $STUB_ENABLED " in *" $2 "*) echo enabled; exit 0 ;; esac
    if [ -e "$R/etc/systemd/system/$2" ]; then echo disabled; exit 1; fi
    case " $STUB_UNITS " in *" $2 "*) echo disabled; exit 1 ;; esac
    echo not-found; exit 4 ;;
  show) echo "${STUB_RUNTIME_WD:-0}"; exit 0 ;;
  --no-reload)
    [ "$2" = enable ] || exit 1
    mkdir -p "$R/etc/systemd/system/sysinit.target.wants"
    ln -sf "/etc/systemd/system/$3" "$R/etc/systemd/system/sysinit.target.wants/$3"
    exit 0 ;;
esac
echo "unexpected systemctl $*" >&2
exit 1
''',
    'sysctl': r'''#!/bin/sh
echo "sysctl $*" >> "$STUB_LOG"
[ "$1" = -q ] && [ "$2" = -p ] || exit 1
grep -v '^#' "$3" | while read -r k eq v; do
  [ -n "$k" ] || continue
  p="$HWR_ROOT/proc/sys/$(printf '%s' "$k" | tr . /)"
  [ -f "$p" ] && echo "$v" > "$p"
done
exit 0
''',
}

AMD_ALIASES = ('pci:v00001022d0000790Bsv*sd*bc*sc*i* pci:v00001022d0000780Bsv*sd*bc*sc*i* '
               'pci:v00001002d00004385sv*sd*bc*sc*i*')
SHIPPED = 'ipmi_watchdog sp5100_tco iTCO_wdt wdat_wdt efi_pstore'
BLACKLIST = 'ipmi_watchdog sp5100_tco iTCO_wdt wdat_wdt softdog'
BOOT_ID = '6f1c0e2a-1111-2222-3333-444455556666'
PVE_DEFAULT = '# select watchdog module (default is softdog)\n#WATCHDOG_MODULE=ipmi_watchdog\n'

# name -> (files under the root, stub env, absent binaries)
#   files: path -> text ('/' suffix = directory)
BASE_FILES = {
    'proc/sys/kernel/panic': '0\n', 'proc/sys/kernel/softlockup_panic': '0\n',
    'proc/sys/kernel/hardlockup_panic': '0\n', 'proc/sys/kernel/hung_task_panic': '0\n',
    'proc/sys/kernel/nmi_watchdog': '1\n', 'proc/sys/kernel/random/boot_id': BOOT_ID + '\n',
    'proc/cpuinfo': 'processor\t: 0\nflags\t\t: fpu vme de pse\n',
    'sys/bus/pci/devices/0000:00:02.0/modalias': 'pci:v00001022d00001630sv00001F4Csd0000B020bc03sc00i00\n',
}
SOFTDOG = {'sys/class/watchdog/watchdog0/identity': 'Software Watchdog\n',
           'sys/class/watchdog/watchdog0/state': 'active\n', 'sys/class/watchdog/watchdog0/bootstatus': '0\n',
           'sys/class/watchdog/watchdog0/timeout': '10\n', 'sys/module/softdog/': ''}
AMD_SMBUS = {'sys/bus/pci/devices/0000:00:14.0/modalias': 'pci:v00001022d0000790Bsv00001F4Csd0000B020bc0Csc05i00\n'}
INTEL_LPC = {'sys/bus/platform/devices/iTCO_wdt/modalias': 'platform:iTCO_wdt\n',
             'sys/bus/pci/devices/0000:00:1f.0/modalias': 'pci:v00008086d00007A06sv00001043sd00008882bc06sc01i00\n'}
NO_PSTORE = {'sys/module/pstore/parameters/backend': '(null)\n', 'sys/fs/pstore/': ''}
PVE = {'usr/sbin/watchdog-mux': '', 'etc/default/pve-ha-manager': PVE_DEFAULT, 'run/systemd/system/': '',
       'sys/firmware/efi/': ''}
STUB_COMMON = {'STUB_SHIPPED': SHIPPED, 'STUB_BLACKLIST': BLACKLIST, 'STUB_ALIAS_sp5100_tco': AMD_ALIASES,
               'STUB_ALIAS_iTCO_wdt': 'platform:iTCO_wdt', 'STUB_ALIAS_wdat_wdt': 'platform:wdat_wdt',
               'STUB_UNITS': 'systemd-pstore.service watchdog-mux.service'}

# journalctl output captured on defiance 2026-12-23 (shortened): boots -2 and -1 here stop on ordinary lines (hard
# freezes the SP5100 watchdog reset), boot -3 ends with the clean shutdown of a scheduled reboot, boot -4 ended
# outside the 14-day window, and index 0 is the running boot.
FROZE1, FROZE2, CLEAN, OLD, CURRENT = ('a40eeced63d54a1cb747d220e1cf7605', '351b9531e5664397bc46730dbbb73e91',
                                       'c6e96f76f57f48f8bf65eeb88992ae5c', '0d5c0c3d2b2b4c1a9e8f7a6b5c4d3e21',
                                       BOOT_ID.replace('-', ''))
NOW = 1797960000      # 2026-12-22 23:20 UTC
NUT = 'nut-monitor[1212]: UPS [Liberty@10.0.0.14]: connect failed: Connection failure: No route to host'


def _boot(bid, end, lines):
    """<bid>.short-unix and <bid>.short as journalctl prints them (the probe only reads the last entry's epoch and
    whether the tail holds a shutdown marker)."""
    unix = ''.join('%d.%06d defiance %s\n' % (end - len(lines) + i, i, line) for i, line in enumerate(lines, 1))
    short = ''.join('Dec 19 11:41:%02d defiance %s\n' % (i % 60, line) for i, line in enumerate(lines, 1))
    return {'stub_journal/%s.short-unix' % bid: unix, 'stub_journal/%s.short' % bid: short}


CLEAN_TAIL = ["systemd[1]: Using hardware watchdog 'SP5100 TCO timer', version 0, device /dev/watchdog0",
              'kernel: watchdog: watchdog0: watchdog did not stop!',
              'systemd-shutdown[1]: Syncing filesystems and block devices.',
              'systemd-shutdown[1]: Sending SIGTERM to remaining processes...',
              'systemd-journald[422]: Journal stopped']
JOURNAL = {
    'var/log/journal/': '',
    'stub_journal/list-boots': (
        'IDX BOOT ID                          FIRST ENTRY                 LAST ENTRY\n'
        ' -4 %s Mon 2026-11-30 03:10:00 CST Mon 2026-11-30 03:10:30 CST\n'
        ' -3 %s Sat 2026-12-19 01:00:00 CST Sat 2026-12-19 11:41:32 CST\n'
        ' -2 %s Sat 2026-12-19 11:42:14 CST Sun 2026-12-20 21:45:10 CST\n'
        ' -1 %s Sun 2026-12-20 21:46:11 CST Mon 2026-12-21 03:15:15 CST\n'
        '  0 %s Mon 2026-12-21 03:15:33 CST Tue 2026-12-22 17:20:00 CST\n' % (OLD, FROZE1, FROZE2, CLEAN, CURRENT)),
    **_boot(OLD, 1796022630, [NUT, NUT]),              # 2026-11-30: outside the window, never reported
    **_boot(FROZE1, 1797702092, [NUT] * 70),
    **_boot(FROZE2, 1797824710, [NUT] * 70),
    **_boot(CLEAN, 1797844515, [NUT] * 70 + CLEAN_TAIL),
}

SCENARIOS = {
    'amd_pve': ({**BASE_FILES, **SOFTDOG, **AMD_SMBUS, **NO_PSTORE, **PVE},
                {'STUB_ACTIVE': 'watchdog-mux.service', 'STUB_ENABLED': 'systemd-pstore.service',
                 'STUB_WDID_sp5100_tco': 'SP5100 TCO timer'}, ()),
    'intel_debian': ({**BASE_FILES, **INTEL_LPC, **NO_PSTORE, 'run/systemd/system/': '', 'sys/firmware/efi/': ''},
                     {'STUB_WDID_iTCO_wdt': 'iTCO_wdt', 'STUB_RUNTIME_WD': '0'}, ()),
    'vm': ({**BASE_FILES, **NO_PSTORE, 'run/systemd/system/': '', 'sys/firmware/efi/': ''},
           {'STUB_VIRT': 'kvm'}, ()),
    'unraid': ({**BASE_FILES, **AMD_SMBUS, **NO_PSTORE, 'etc/unraid-version': 'version="7.0.0"\n'},
               {'STUB_WDID_sp5100_tco': 'SP5100 TCO timer'}, ('systemd-detect-virt', 'systemctl')),
    'no_hw_watchdog': ({**BASE_FILES, **NO_PSTORE, 'run/systemd/system/': ''},
                       {'STUB_ENABLED': 'systemd-pstore.service'}, ()),
    'tco_disabled_in_firmware': ({**BASE_FILES, **SOFTDOG, **AMD_SMBUS, **NO_PSTORE, **PVE},
                                 {'STUB_ACTIVE': 'watchdog-mux.service', 'STUB_ENABLED': 'systemd-pstore.service'},
                                 ()),
    'crash_records': ({**BASE_FILES, **SOFTDOG, **PVE,
                       'sys/class/watchdog/watchdog1/identity': 'SP5100 TCO timer\n',
                       'sys/class/watchdog/watchdog1/bootstatus': '32\n',
                       'sys/module/pstore/parameters/backend': 'efi_pstore\n',
                       'sys/fs/pstore/dmesg-efi_pstore-173375000001': 'Kernel panic - not syncing\n',
                       'var/lib/systemd/pstore/173370000/dmesg.txt': 'old panic\n',
                       'var/lib/systemd/pstore/acknowledged/173000000/dmesg.txt': 'acked\n'},
                      {'STUB_ACTIVE': 'watchdog-mux.service', 'STUB_ENABLED': 'systemd-pstore.service'}, ()),
    'unclean_boots': ({**BASE_FILES, **SOFTDOG, **PVE, **JOURNAL,
                       'sys/class/watchdog/watchdog1/identity': 'SP5100 TCO timer\n',
                       'sys/class/watchdog/watchdog1/bootstatus': '0\n',
                       'sys/module/pstore/parameters/backend': 'efi_pstore\n', 'sys/fs/pstore/': '',
                       'var/lib/systemd/pstore/acknowledged/173000000/dmesg.txt': 'acked\n'},
                      {'STUB_ACTIVE': 'watchdog-mux.service', 'STUB_ENABLED': 'systemd-pstore.service',
                       'HWR_NOW': str(NOW)}, ()),
    'volatile_journal': ({**BASE_FILES, **SOFTDOG, **PVE,
                          'stub_journal/list-boots': '  0 %s Mon 2026-12-21 03:15:33 CST Tue 2026-12-22 17:20:00 CST\n'
                          % CURRENT},
                         {'STUB_ACTIVE': 'watchdog-mux.service', 'STUB_ENABLED': 'systemd-pstore.service',
                          'HWR_NOW': str(NOW)}, ()),
}


def build(tmp_path, name):
    """The scratch root, stub bin dir, PATH and environment for one scenario."""
    files, stub_env, absent = SCENARIOS[name]
    root = tmp_path / ('root_' + name)
    for rel, text in files.items():
        path = root / rel
        if rel.endswith('/'):
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    stubs = tmp_path / ('stubs_' + name)
    stubs.mkdir()
    has_journal = any(rel.startswith('stub_journal/') for rel in files)
    for stub, text in STUBS.items():
        if stub == 'journalctl' and not has_journal:
            continue          # the older scenarios model hosts without journal fixtures: no journalctl at all
        if stub not in absent:
            (stubs / stub).write_text(text)
            (stubs / stub).chmod(0o755)
    tools = tmp_path / 'tools'
    if not tools.exists():
        tools.mkdir()
        for tool in TOOLS:
            path = shutil.which(tool)
            assert path, tool
            (tools / tool).symlink_to(path)
    env = dict(STUB_COMMON, **stub_env)
    env.update(PATH='%s:%s' % (stubs, tools), HWR_ROOT=str(root), STUB_LOG=str(tmp_path / ('calls_%s.log' % name)))
    return root, env


def probe_env():
    """The probe's HWR_* inputs, rendered from the config as the task's environment: block does."""
    modules = '\n'.join('%s %s %s' % (m['module'], m.get('match', 'modalias'), ' '.join(m.get('paths', [])))
                        for m in CONFIG['hw_resilience_watchdog_modules']) + '\n'
    return {'HWR_MODULES': modules,
            'HWR_SYSCTLS': ' '.join(list(CONFIG['hw_resilience_sysctls']) + CONFIG['hw_resilience_sysctls_report']),
            'HWR_UNIT': CONFIG['hw_resilience_unit'], 'HWR_DROPIN': CONFIG['hw_resilience_dropin'],
            'HWR_SYSCTL_FILE': CONFIG['hw_resilience_sysctl_file'],
            'HWR_PVE_DEFAULT': CONFIG['hw_resilience_pve_default'], 'HWR_STATE_DIR': CONFIG['hw_resilience_state_dir'],
            'HWR_PSTORE_ARCHIVE': CONFIG['hw_resilience_pstore_archive'], 'HWR_ACK_DIR': CONFIG['hw_resilience_ack_dir'],
            'HWR_BOOT_WINDOW_DAYS': str(CONFIG['hw_resilience_boot_window_days']),
            'HWR_BOOT_TAIL': str(CONFIG['hw_resilience_boot_tail_lines']),
            'HWR_BOOT_CLEAN_RE': CONFIG['hw_resilience_boot_clean_markers']}


def probe_script():
    tasks = yaml.safe_load(PROBE_FILE.read_text())
    script = tasks[0]['ansible.builtin.shell']
    assert '{{' not in script, 'the probe script takes its inputs from the environment, not Jinja'
    return script


# ── 1. The probe script: same output under dash and bash ─────────────────────────────────────────────────────────
@pytest.mark.skipif(len(SHELLS) < 2, reason='needs both dash and bash')
@pytest.mark.parametrize('name', list(SCENARIOS))
def test_probe_same_under_dash_and_bash(tmp_path, name):
    _, env = build(tmp_path, name)
    env.update(probe_env())
    outputs = {}
    for shell in SHELLS:
        proc = subprocess.run([shutil.which(shell), '-c', probe_script()], capture_output=True, text=True,
                              timeout=60, env=env)
        assert 'not found' not in proc.stderr and 'Syntax error' not in proc.stderr, (shell, proc.stderr)
        assert proc.returncode == 0, (shell, proc.stderr)
        outputs[shell] = proc.stdout
    assert outputs['dash'] == outputs['bash'], outputs
    out = outputs['dash']
    assert out.endswith('end\n')
    if name == 'amd_pve':
        assert 'virt=none\n' in out and 'platform=pve\n' in out and 'efi=1\n' in out
        assert 'mod|sp5100_tco|1|0|1|1\n' in out          # shipped, not loaded, blacklisted, hardware present
        assert 'mod|iTCO_wdt|1|0|1|0\n' in out
        assert 'wd|watchdog0|Software Watchdog|active|0|10|\n' in out
        assert 'sysctl|kernel.panic|0\n' in out and 'pstore_backend=(null)\n' in out
    if name == 'intel_debian':
        assert 'platform=systemd\n' in out and 'mod|iTCO_wdt|1|0|1|1\n' in out and 'mod|sp5100_tco|1|0|1|0\n' in out
    if name == 'vm':
        assert 'virt=kvm\n' in out
    if name == 'unraid':
        assert 'virt=none\n' in out and 'virt_source=cpuinfo\n' in out and 'platform=unraid\n' in out
        assert 'pstore_unit=none\n' in out
    if name == 'unclean_boots':
        assert 'journal_persistent=1\n' in out
        assert re.findall(r'^boot\|.*$', out, re.M) == ['boot|%s|1797702092|0' % FROZE1, 'boot|%s|1797824710|0' % FROZE2,
                                                       'boot|%s|1797844515|1' % CLEAN]   # not OLD (window), not 0
    if name == 'volatile_journal':
        assert 'journal_persistent=0\n' in out and 'boot|' not in out
    if name in SCENARIOS and not any(rel.startswith('stub_journal/') for rel in SCENARIOS[name][0]):
        assert 'journal_persistent' not in out          # no journalctl: the boot scan is skipped
    if name == 'crash_records':
        assert 'pstore|dmesg-efi_pstore-173375000001\n' in out and 'archived|173370000\n' in out
        assert 'archived|acknowledged' not in out and 'ack|173000000\n' in out
        assert 'wd|watchdog1|SP5100 TCO timer|unknown|32||\n' in out


def test_probe_cpuinfo_fallback_sees_a_vm(tmp_path):
    """No systemd-detect-virt (unRAID-like): the hypervisor CPU flag marks a VM."""
    root, env = build(tmp_path, 'unraid')
    (root / 'proc' / 'cpuinfo').write_text('flags\t\t: fpu vme hypervisor\n')
    env.update(probe_env())
    out = subprocess.run(['/bin/sh', '-c', probe_script()], capture_output=True, text=True, env=env, check=True).stdout
    assert 'virt=vm\n' in out


# ── 2. The real task files in ansible-playbook ──────────────────────────────────────────────────────────────────
def _ansible_playbook():
    local = Path(sys.executable).parent / 'ansible-playbook'
    return str(local) if local.exists() else shutil.which('ansible-playbook')


class Runner:
    def __init__(self, tmp_path, name):
        self.tmp, self.name = tmp_path, name
        self.root, self.env = build(tmp_path, name)
        self.dir = tmp_path / 'play'
        if not self.dir.exists():
            self.dir.mkdir()
            for d in ('tasks', 'vars', 'filter_plugins'):
                (self.dir / d).symlink_to(ROOT / d)
        self.log = Path(self.env['STUB_LOG'])

    def run(self, tasks, extra=None, check=False):
        out_file = self.tmp / ('out_%s.json' % self.name)
        play = {'name': self.name, 'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
                'vars_files': [str(ROOT / 'group_vars' / 'all' / '70_hardware_resilience.yaml')],
                'environment': self.env,
                'tasks': tasks + [{'name': 'Save', 'ansible.builtin.copy': {
                    'content': '{{ _out | to_json }}', 'dest': str(out_file)},
                    'check_mode': False, 'changed_when': False}]}
        path = self.dir / 'play.yaml'
        path.write_text(yaml.safe_dump([play], sort_keys=False))
        extra_vars = dict({'ansible_become': False, 'ansible_python_interpreter': sys.executable,
                           'hw_resilience_root': str(self.root), 'backup_base_dir': str(self.tmp / 'backup')},
                          **(extra or {}))
        env = dict(os.environ, ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
                   ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false',
                   ANSIBLE_FILTER_PLUGINS=str(ROOT / 'filter_plugins'))
        env.pop('ANSIBLE_CONFIG', None)
        cmd = [_ansible_playbook(), '-i', 'localhost,', str(path), '-e', json.dumps(extra_vars)]
        if check:
            cmd.append('--check')
        proc = subprocess.run(cmd, cwd=self.dir, env=env, capture_output=True, text=True, timeout=300, check=False)
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, out
        changed = int(re.search(r'changed=(\d+)', out).group(1))
        return json.loads(out_file.read_text()), changed, out

    def resilience(self, apply=False, check=False):
        tasks = [{'name': 'Hardware resilience', 'ansible.builtin.include_tasks': 'tasks/host/hardware_resilience.yaml'},
                 {'name': 'Collect', 'ansible.builtin.set_fact': {
                     '_out': {'plan': '{{ _hwr_plan }}', 'final': '{{ _hwr_final }}',
                              'applied': '{{ _hwr_applied }}'}}}]
        extra = {'hw_resilience_apply': True, 'hw_resilience_hosts': 'localhost'} if apply else {}
        return self.run(tasks, extra=extra, check=check)

    def health(self):
        tasks = [{'name': 'Reset', 'ansible.builtin.set_fact': {'host_health_issues': []}},
                 {'name': 'Check', 'ansible.builtin.include_tasks': 'tasks/health/38_hardware_resilience.yaml'},
                 {'name': 'Collect', 'ansible.builtin.set_fact': {'_out': '{{ host_health_issues }}'}}]
        rows, _, _ = self.run(tasks)
        return {r['check_name']: r for r in rows}

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def mutations(self):
        """The calls that change something (the probe's queries left out)."""
        return [c for c in self.calls() if c != 'modprobe --showconfig'
                and not c.startswith(('systemctl is-active', 'systemctl is-enabled', 'systemctl show'))]

    def written(self):
        """Files the apply created or changed under the root (relative paths)."""
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob('*')
                      if (p.is_file() or p.is_symlink()) and not str(p.relative_to(self.root)).startswith(
                          ('proc/', 'sys/', 'usr/', 'run/')))


needs_ansible = pytest.mark.skipif(not _ansible_playbook(), reason='ansible-playbook not installed')


@needs_ansible
def test_amd_proxmox_node_gets_sp5100_tco(tmp_path):
    r = Runner(tmp_path, 'amd_pve')
    before = r.health()
    assert before['hardware_resilience']['status'] == 'warning'
    assert 'watchdog: set WATCHDOG_MODULE=sp5100_tco' in before['hardware_resilience']['detail']
    assert before['crash_records']['status'] == 'ok'

    report, changed, _ = r.resilience()
    assert changed == 0 and not report['applied']
    plan = report['plan']
    assert (plan['mode'], plan['watchdog']['status'], plan['watchdog']['module']) == ('apply', 'needs_config',
                                                                                      'sp5100_tco')
    assert plan['watchdog']['blacklisted'] and plan['watchdog']['load_now'] and plan['pstore']['load_module']
    assert sorted(plan['sysctl']['drift']) == ['kernel.hardlockup_panic', 'kernel.panic', 'kernel.softlockup_panic']
    assert r.mutations() == []                              # report only: no load, no write
    assert (r.root / 'etc/default/pve-ha-manager').read_text() == PVE_DEFAULT

    # check mode: nothing written, nothing loaded
    _, _, _ = r.resilience(apply=True, check=True)
    assert (r.root / 'etc/default/pve-ha-manager').read_text() == PVE_DEFAULT
    assert not (r.root / 'etc/sysctl.d').exists()
    assert r.mutations() == []

    result, changed, out = r.resilience(apply=True)
    assert result['applied'] and changed > 0
    assert 'WATCHDOG_MODULE=sp5100_tco\n' in (r.root / 'etc/default/pve-ha-manager').read_text()
    assert '#WATCHDOG_MODULE=ipmi_watchdog' in (r.root / 'etc/default/pve-ha-manager').read_text()
    sysctl = (r.root / 'etc/sysctl.d/90-hardware-resilience.conf').read_text()
    assert 'kernel.panic = 10\n' in sysctl and 'kernel.softlockup_panic = 1\n' in sysctl
    assert 'hung_task_panic' not in sysctl.replace('kernel.hung_task_panic is left off', '')
    assert (r.root / 'etc/modules-load.d/hardware-resilience.conf').read_text().endswith('efi_pstore\n')
    assert (r.root / 'proc/sys/kernel/panic').read_text().strip() == '10'
    for path in ('etc/default/pve-ha-manager', 'etc/sysctl.d/90-hardware-resilience.conf'):
        assert oct((r.root / path).stat().st_mode & 0o777) == '0o644'
    calls = r.calls()
    assert 'modprobe sp5100_tco' in calls and 'modprobe efi_pstore' in calls
    # never a restart of watchdog-mux / pve-ha-lrm, never a systemd watchdog on a PVE node
    assert not any('restart' in c or 'pve-ha-lrm' in c or 'stop' in c for c in calls), calls
    assert not (r.root / 'etc/systemd/system.conf.d').exists()
    final = result['final']
    assert final['actions'] == [] and final['watchdog']['status'] == 'pending_reboot'
    assert 'Never restart watchdog-mux' in out

    after = r.health()
    assert after['hardware_resilience']['status'] == 'warning'
    assert after['hardware_resilience']['detail'].startswith('reboot pending: hardware watchdog sp5100_tco')

    # idempotent: a second apply changes nothing
    again, changed, _ = r.resilience(apply=True)
    assert changed == 0 and again['plan']['actions'] == []

    # after the reboot: watchdog-mux loaded sp5100_tco as watchdog0 and holds it open
    for p in ('sys/class/watchdog/watchdog0', 'sys/class/watchdog/watchdog1'):
        shutil.rmtree(r.root / p)
    wd0 = r.root / 'sys/class/watchdog/watchdog0'
    wd0.mkdir()
    (wd0 / 'identity').write_text('SP5100 TCO timer\n')
    (wd0 / 'state').write_text('active\n')
    rebooted = r.health()
    assert rebooted['hardware_resilience']['status'] == 'ok', rebooted
    assert 'watchdog' in rebooted['hardware_resilience']['value'] and 'active' in rebooted['hardware_resilience']['value']


@needs_ansible
def test_intel_debian_gets_itco_and_systemd_watchdog(tmp_path):
    r = Runner(tmp_path, 'intel_debian')
    report, _, _ = r.resilience()
    plan = report['plan']
    assert (plan['platform'], plan['watchdog']['module']) == ('systemd', 'iTCO_wdt')
    assert plan['watchdog']['write_unit'] and plan['watchdog']['write_dropin'] and plan['pstore']['enable_unit']

    result, _, _ = r.resilience(apply=True)
    unit = (r.root / 'etc/systemd/system/hardware-watchdog-load.service').read_text()
    assert 'ExecStart=/sbin/modprobe iTCO_wdt' in unit and 'ConditionVirtualization=no' in unit
    dropin = (r.root / 'etc/systemd/system.conf.d/60-hardware-watchdog.conf').read_text()
    assert 'RuntimeWatchdogSec=30s' in dropin and 'RebootWatchdogSec=10min' in dropin
    wants = r.root / 'etc/systemd/system/sysinit.target.wants'
    assert (wants / 'hardware-watchdog-load.service').is_symlink() and (wants / 'systemd-pstore.service').is_symlink()
    assert not (r.root / 'etc/default/pve-ha-manager').exists()
    calls = r.calls()
    assert 'systemctl --no-reload enable hardware-watchdog-load.service' in calls
    assert not any('daemon-re' in c or 'restart' in c for c in calls), calls
    assert result['final']['actions'] == [] and result['final']['watchdog']['status'] == 'pending_reboot'
    _, changed, _ = r.resilience(apply=True)
    assert changed == 0


@pytest.mark.parametrize('name', ['vm', 'unraid'])
@needs_ansible
def test_vm_and_unraid_are_never_changed(tmp_path, name):
    r = Runner(tmp_path, name)
    result, changed, _ = r.resilience(apply=True)
    assert changed == 0 and r.written() == ([] if name == 'vm' else ['etc/unraid-version'])
    assert r.mutations() == []
    rows = r.health()
    if name == 'vm':
        assert result['plan']['mode'] == 'skip' and not result['plan']['applicable']
        assert rows == {'hardware_resilience': {'check_name': 'hardware_resilience', 'status': 'ok',
                                                'value': 'not applicable (kvm)', 'detail': ''}}
    else:
        assert result['plan']['mode'] == 'report_only' and result['plan']['watchdog']['module'] == 'sp5100_tco'
        assert rows['hardware_resilience']['status'] == 'ok'
        assert rows['hardware_resilience']['value'].startswith('report only (unraid)')
        assert rows['crash_records']['status'] == 'ok'


@needs_ansible
def test_no_hardware_watchdog_is_reported_not_failed(tmp_path):
    r = Runner(tmp_path, 'no_hw_watchdog')
    result, _, _ = r.resilience(apply=True)
    assert result['plan']['watchdog']['status'] == 'unavailable'
    assert any('no usable hardware watchdog' in n for n in result['plan']['notes'])
    assert not (r.root / 'etc/systemd/system/hardware-watchdog-load.service').exists()
    assert (r.root / 'etc/sysctl.d/90-hardware-resilience.conf').exists()     # crash capture still applied
    assert not (r.root / 'etc/modules-load.d/hardware-resilience.conf').exists()   # not UEFI: no efi_pstore
    assert any('not UEFI' in n for n in result['final']['notes'])
    assert r.health()['hardware_resilience']['status'] == 'ok'


@needs_ansible
def test_tco_disabled_in_firmware_leaves_a_marker_and_no_config(tmp_path):
    r = Runner(tmp_path, 'tco_disabled_in_firmware')
    result, _, _ = r.resilience(apply=True)
    assert 'modprobe sp5100_tco' in r.calls()
    marker = r.root / 'var/lib/hardware-resilience/watchdog-unusable-sp5100_tco'
    assert marker.exists() and 'No such device' in marker.read_text()
    assert 'WATCHDOG_MODULE=' not in (r.root / 'etc/default/pve-ha-manager').read_text().replace('#WATCHDOG', '')
    assert result['final']['watchdog']['status'] == 'unavailable'
    assert r.health()['hardware_resilience']['status'] == 'ok'      # nothing an apply can fix: no warning
    _, changed, _ = r.resilience(apply=True)
    assert changed == 0


@needs_ansible
def test_crash_records_are_critical(tmp_path):
    r = Runner(tmp_path, 'crash_records')
    rows = r.health()
    row = rows['crash_records']
    assert row['status'] == 'critical'
    saved = list((tmp_path / 'backup' / 'localhost' / 'crash').iterdir())
    assert row['value'] == '3 crash record(s); text in localhost/crash/%s' % saved[0].name and len(saved) == 1
    text = saved[0].read_text()
    assert 'Kernel panic - not syncing' in text and 'old panic' in text and 'acked' not in text
    assert saved[0].stat().st_mode & 0o777 == 0o600
    assert row['detail'] == ('pstore: dmesg-efi_pstore-173375000001; archived: 173370000; '
                             'watchdog reset: boot %s' % BOOT_ID)
    # acknowledged by moving aside / touching the boot marker
    ack = r.root / 'var/lib/systemd/pstore/acknowledged'
    (r.root / 'var/lib/systemd/pstore/173370000').rename(ack / '173370000')
    (r.root / 'sys/fs/pstore/dmesg-efi_pstore-173375000001').unlink()
    (ack / ('watchdog-reset-' + BOOT_ID)).write_text('')
    assert r.health()['crash_records'] == {'check_name': 'crash_records', 'status': 'ok', 'value': 'none', 'detail': ''}


@needs_ansible
def test_unclean_boots_are_critical_until_acknowledged(tmp_path):
    """Two hard freezes (journal stops without a shutdown, no pstore) are critical; the clean reboot, the boot outside
    the window and the running boot are not reported. Each is acknowledged on its own."""
    r = Runner(tmp_path, 'unclean_boots')
    row = r.health()['crash_records']
    assert row['status'] == 'critical'
    assert row['value'] == ('2 crash record(s), 2 unclean boot(s) with no pstore record '
                            '(hard freeze, watchdog reset or power loss); '
                            'text in localhost/crash/localhost_crash_records_2026-12-20_214510.txt')
    folder = tmp_path / 'backup' / 'localhost' / 'crash'
    text = next(folder.iterdir()).read_text()
    assert 'boot %s: last journal lines' % FROZE1 in text and FROZE2 in text and CLEAN not in text and NUT in text
    r.health()
    assert len(list(folder.iterdir())) == 1          # the same records: the same file
    assert row['detail'] == ('unclean boot: ended 2026-12-19 17:41 UTC (boot %s); '
                             'unclean boot: ended 2026-12-21 03:45 UTC (boot %s)' % (FROZE1, FROZE2))
    ack = r.root / 'var/lib/systemd/pstore/acknowledged'
    (ack / ('unclean-boot-' + FROZE1)).write_text('')
    row = r.health()['crash_records']
    assert row['detail'] == 'unclean boot: ended 2026-12-21 03:45 UTC (boot %s)' % FROZE2
    (ack / ('unclean-boot-' + FROZE2)).write_text('')
    assert r.health()['crash_records'] == {'check_name': 'crash_records', 'status': 'ok', 'value': 'none', 'detail': ''}


@needs_ansible
def test_crash_text_that_cannot_be_saved_is_said(tmp_path):
    """An unwritable backup share never hides the crash records themselves."""
    r = Runner(tmp_path, 'crash_records')
    (tmp_path / 'backup').write_text('a file where the share should be')
    row = r.health()['crash_records']
    assert row['status'] == 'critical' and 'archived: 173370000' in row['detail']
    assert row['value'].startswith('3 crash record(s); text NOT saved off the host (')


@needs_ansible
def test_volatile_journal_reports_detection_off(tmp_path):
    r = Runner(tmp_path, 'volatile_journal')
    rows = r.health()
    assert 'unclean-boot detection off (volatile journal)' in rows['hardware_resilience']['value']
    assert rows['crash_records']['status'] == 'ok'


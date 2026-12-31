"""Health probes run against stub binaries: SMART (15), ZFS (24), BTRFS (25), journal errors (12), OOM kills (13),
UPS (26).

Two layers, nothing touches a real disk, pool or journal:
  - the probe's shell script, taken verbatim from the task file, runs under dash AND bash (Debian, Ubuntu and PVE run
    shell tasks with /bin/sh = dash; unRAID's /bin/sh is bash). Both must give the same output.
  - the real task file runs in ansible-playbook (its /bin/sh), and the host_health_issues row it records is checked:
    a broken probe must give check_error, never ok.
PATH holds only the stubs plus symlinks to the few tools the scripts use, so "binary absent" is really absent.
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
HEALTH = ROOT / 'tasks' / 'health'
TOOLS = ['awk', 'basename', 'cat', 'grep', 'head', 'sed', 'sort', 'tail', 'tr', 'wc']
SHELLS = [s for s in ('dash', 'bash') if shutil.which(s)]

STUBS = {
    'smartctl': r'''#!/bin/sh
echo "$*" >> "$STUB_LOG"
if [ "$1" = "--scan" ]; then printf '%b' "$SMART_SCAN"; exit "${SMART_SCAN_RC:-0}"; fi
for a in "$@"; do dev=$a; done
n=$(basename "$dev")
eval "rc=\${SMART_RC_$n:-0}"
eval "txt=\${SMART_TXT_$n:-}"
if [ -n "$txt" ]; then echo "$txt"
elif [ $((rc & 8)) -ne 0 ]; then echo "SMART overall-health self-assessment test result: FAILED!"
elif [ $((rc & 2)) -ne 0 ]; then echo "Smartctl open device: $dev failed: No such device"
else echo "SMART overall-health self-assessment test result: PASSED"; fi
exit "$rc"
''',
    'zpool': r'''#!/bin/sh
case "$1" in
  list) printf '%b' "$ZPOOL_LIST"; [ -n "$ZPOOL_ERR" ] && echo "$ZPOOL_ERR" >&2; exit "${ZPOOL_LIST_RC:-0}" ;;
  status) printf '%b' "$ZPOOL_STATUS"; exit 0 ;;
esac
exit 2
''',
    # Real findmnt prints a tree (nested mounts prefixed with "`-") unless -l is given; FINDMNT_TREE models that.
    'findmnt': r'''#!/bin/sh
case " $* " in *" -l "*) printf '%b' "$FINDMNT_OUT"; exit 0 ;; esac
if [ -n "$FINDMNT_TREE" ]; then printf '%b' "$FINDMNT_TREE"; else printf '%b' "$FINDMNT_OUT"; fi
''',
    'btrfs': r'''#!/bin/sh
for a in "$@"; do last="$a"; done
case "$last" in /*) ;; *) echo "ERROR: cannot access '$last': No such file or directory" >&2; exit 1 ;; esac
[ -n "$BTRFS_ERR" ] && echo "$BTRFS_ERR" >&2
printf '%b' "$BTRFS_STATS"
exit "${BTRFS_RC:-0}"
''',
    'journalctl': r'''#!/bin/sh
echo "$*" >> "$STUB_LOG"
[ -n "$JOURNAL_ERR" ] && echo "$JOURNAL_ERR" >&2
printf '%b' "$JOURNAL_OUT"
exit "${JOURNAL_RC:-0}"
''',
    'upsc': r'''#!/bin/sh
if [ "$1" = "-l" ]; then printf '%b' "$UPS_NAMES"; exit 0; fi
printf '%b' "$UPS_VARS"
''',
    # A service that hangs: the real timeout would stop upsc after 10 s with exit code 124
    'timeout': r'''#!/bin/sh
shift
if [ "$UPS_HANG" = "$2" ]; then exit 124; fi
exec "$@"
''',
}

# ── Scenarios: (name, env, absent binaries, expected (status, value, detail substring)) ──────────────────────────
SCAN2 = '/dev/sda -d sat # /dev/sda [SAT], ATA device\n/dev/nvme0 -d nvme # /dev/nvme0, NVMe device\n'
SMART = [
    ('ok', {'SMART_SCAN': SCAN2}, (), ('ok', '2 disk(s) ok', '')),
    ('failing', {'SMART_SCAN': SCAN2, 'SMART_RC_sda': '8'}, (), ('critical', '1 disk(s) failing', 'failing: sda')),
    ('failed_text', {'SMART_SCAN': SCAN2, 'SMART_TXT_sda': 'SMART overall-health self-assessment test result: FAILED!'},
     (), ('critical', '1 disk(s) failing', 'failing: sda')),
    ('prefail', {'SMART_SCAN': SCAN2, 'SMART_RC_nvme0': '32'}, (), ('warning', '1 disk(s) prefail', 'prefail: nvme0')),
    ('prefail_now', {'SMART_SCAN': SCAN2, 'SMART_RC_sda': '16'}, (), ('warning', '1 disk(s) prefail', 'prefail: sda')),
    # Owner decision 2026-12-09: a disk smartctl lists but cannot open is a warning, listed in the detail.
    ('unreadable', {'SMART_SCAN': SCAN2, 'SMART_RC_sda': '2'}, (), ('warning', '1 disk(s) unreadable', 'unreadable: sda')),
    ('unreadable_cmdline', {'SMART_SCAN': SCAN2, 'SMART_RC_nvme0': '1'}, (),
     ('warning', '1 disk(s) unreadable', 'unreadable: nvme0')),
    ('unreadable_and_prefail', {'SMART_SCAN': SCAN2, 'SMART_RC_sda': '2', 'SMART_RC_nvme0': '32'}, (),
     ('warning', '1 disk(s) unreadable', 'unreadable: sda; prefail: nvme0')),
    ('mixed', {'SMART_SCAN': SCAN2, 'SMART_RC_sda': '8', 'SMART_RC_nvme0': '2'}, (),
     ('critical', '1 disk(s) failing', 'failing: sda; unreadable: nvme0')),
    ('log_bits_only', {'SMART_SCAN': SCAN2, 'SMART_RC_sda': '192'}, (), ('ok', '2 disk(s) ok', '')),
    ('megaraid', {'SMART_SCAN': '/dev/bus/0 -d megaraid,0 # /dev/bus/0 [megaraid_disk_00], SCSI device\n'}, (),
     ('ok', '1 disk(s) ok', '')),
    ('no_disks', {'SMART_SCAN': ''}, (), ('ok', 'no disks found', '')),
    ('scan_error', {'SMART_SCAN': 'smartctl: cannot scan\n', 'SMART_SCAN_RC': '1'}, (),
     ('critical', 'check_error', 'smartctl --scan exit 1: smartctl: cannot scan')),
    ('no_smartctl', {}, ('smartctl',), ('ok', 'not installed', '')),
]
ZFS = [
    ('healthy', {'ZPOOL_LIST': 'rpool\\tONLINE\\ntank\\tONLINE\\n', 'ZPOOL_STATUS': 'all pools are healthy\\n'}, (),
     ('ok', '2 pool(s) healthy', '')),
    ('degraded', {'ZPOOL_LIST': 'rpool\\tONLINE\\ntank\\tDEGRADED\\n', 'ZPOOL_STATUS': '  pool: tank\\n state: DEGRADED\\n'},
     (), ('warning', 'tank:DEGRADED', 'tank:DEGRADED')),
    ('faulted_beats_degraded',
     {'ZPOOL_LIST': 'rpool\\tFAULTED\\ntank\\tDEGRADED\\n', 'ZPOOL_STATUS': '  pool: rpool\\n  pool: tank\\n'}, (),
     ('critical', 'rpool:FAULTED tank:DEGRADED', 'rpool:FAULTED')),
    ('unavail', {'ZPOOL_LIST': 'tank\\tUNAVAIL\\n', 'ZPOOL_STATUS': '  pool: tank\\n'}, (),
     ('critical', 'tank:UNAVAIL', 'tank:UNAVAIL')),
    ('online_with_errors',
     {'ZPOOL_LIST': 'rpool\\tONLINE\\ntank\\tONLINE\\n',
      'ZPOOL_STATUS': '  pool: tank\\n state: ONLINE\\nstatus: One or more devices has experienced an unrecoverable '
                      'error.\\nerrors: 2 data errors, use -v for a list\\n'}, (),
     ('warning', 'tank:ONLINE(errors)', 'tank:ONLINE(errors)')),
    ('no_pools', {'ZPOOL_LIST': 'no pools available\\n'}, (), ('ok', 'no pools', '')),
    ('list_error', {'ZPOOL_LIST_RC': '1', 'ZPOOL_ERR': 'zfs kernel module not loaded'}, (),
     ('critical', 'check_error', 'zfs kernel module not loaded')),
    ('no_zpool', {}, ('zpool',), ('ok', 'not installed', '')),
]
STATS_OK = '[/dev/sda].write_io_errs    0\\n[/dev/sda].read_io_errs     0\\n'
BTRFS = [
    ('healthy', {'FINDMNT_OUT': '/\\n/data\\n', 'BTRFS_STATS': STATS_OK}, (), ('ok', '2 filesystem(s) healthy', '')),
    # unRAID: /var/lib/docker with /var/lib/docker/btrfs nested under it; tree output must not reach btrfs
    ('nested_mounts', {'FINDMNT_OUT': '/var/lib/docker\\n/var/lib/docker/btrfs\\n',
                       'FINDMNT_TREE': '/var/lib/docker\\n`-/var/lib/docker/btrfs\\n', 'BTRFS_STATS': STATS_OK},
     (), ('ok', '2 filesystem(s) healthy', '')),
    ('errors', {'FINDMNT_OUT': '/data\\n', 'BTRFS_STATS': '[/dev/sda].write_io_errs    5\\n[/dev/sda].read_io_errs 0\\n'},
     (), ('critical', 'device errors detected', '/data: 1 error counters;')),
    ('stats_fail', {'FINDMNT_OUT': '/\\n/data\\n', 'BTRFS_RC': '1', 'BTRFS_ERR': 'ERROR: cannot check /data'}, (),
     ('critical', 'check_error', 'device stats unreadable: / /data')),
    ('no_filesystems', {'FINDMNT_OUT': ''}, (), ('ok', 'no filesystems', '')),
    ('no_btrfs', {}, ('btrfs',), ('ok', 'not installed', '')),
]
JOURNAL = [
    ('few', {'JOURNAL_OUT': 'a\\nb\\nb\\nc\\n'}, (), ('ok', '3 errors', '')),
    ('many', {'JOURNAL_OUT': '1\\n2\\n3\\n4\\n5\\n6\\n'}, (), ('warning', '6 errors', '6 journal errors since last check')),
    ('none', {'JOURNAL_OUT': ''}, (), ('ok', '0 errors', '')),
    ('journal_fails', {'JOURNAL_RC': '1', 'JOURNAL_ERR': 'Failed to open journal'}, (),
     ('critical', 'check_error', 'Failed to open journal')),
    ('no_journalctl', {}, ('journalctl',), ('ok', 'not applicable', '')),
]
KILL1 = ('Dec 09 10:00:01 h kernel: Out of memory: Killed process 1234 (java) total-vm:100kB, anon-rss:50kB, '
         'file-rss:0kB, shmem-rss:0kB, UID:0 pgtables:1kB oom_score_adj:0\\n')
KILL2 = ('Dec 09 10:00:02 h kernel: Memory cgroup out of memory: Killed process 99 (node) total-vm:1kB, anon-rss:1kB, '
         'file-rss:0kB, shmem-rss:0kB, UID:1000 pgtables:1kB oom_score_adj:0\\n')
OOM = [
    ('quiet', {'JOURNAL_OUT': 'Dec 09 10:00:01 h kernel: usb 1-1: new device\\n'}, (), ('ok', '0 kills', '')),
    ('kills', {'JOURNAL_OUT': 'Dec 09 10:00:00 h kernel: java invoked oom-killer: gfp_mask=0x0\\n' + KILL1 + KILL2}, (),
     ('critical', '2 kills', '2 OOM kills — processes: java, node')),
    ('journal_fails', {'JOURNAL_RC': '1', 'JOURNAL_ERR': 'Failed to open journal'}, (),
     ('critical', 'check_error', 'Failed to open journal')),
    ('no_journalctl', {}, ('journalctl',), ('ok', 'not applicable', '')),
]



def _ups(status):
    return 'battery.charge: 100\\nbattery.runtime: 675\\nups.status: %s\\nups.status.x: OB\\n' % status


UPS = [
    ('mains', {'UPS_NAMES': 'Liberty\\n', 'UPS_VARS': _ups('OL')}, (), ('ok', 'online', '')),
    ('charging', {'UPS_NAMES': 'Liberty\\n', 'UPS_VARS': _ups('OL CHRG')}, (), ('ok', 'online', '')),
    ('on_battery', {'UPS_NAMES': 'Liberty\\n', 'UPS_VARS': _ups('OB DISCHRG')}, (),
     ('critical', 'not on mains power', 'Liberty: OB DISCHRG, battery 100%, 675 s left')),
    ('old_battery', {'UPS_NAMES': 'Liberty\\n', 'UPS_VARS': _ups('OL RB')}, (),
     ('warning', 'battery needs replacing', 'Liberty: OL RB')),
    ('hung', {'UPS_HANG': '-l'}, (), ('critical', 'not answering', '/etc/rc.d/rc.nut restart')),
    ('hung_driver', {'UPS_NAMES': 'Liberty\\n', 'UPS_HANG': 'Liberty@127.0.0.1'}, (),
     ('critical', 'not answering', 'power cut')),
    ('no_ups', {'UPS_NAMES': ''}, (), ('critical', 'not answering', 'power cut')),
    ('no_nut', {}, ('upsc',), ('critical', 'not answering', 'power cut')),
]

PROBES = {
    '26_ups.yaml': ('Ask the UPS service for its state', 'ups', UPS),
    '15_smart_health.yaml': ('Check SMART health on all checkable disks', 'smart_health', SMART),
    '24_zfs_pool.yaml': ('Check ZFS pool health status', 'zfs_pool', ZFS),
    '25_btrfs_health.yaml': ('Check BTRFS device error counters', 'btrfs_health', BTRFS),
    '12_journal_errors.yaml': ('Count unique journal errors since last check', 'journal_errors', JOURNAL),
    '13_oom_kills.yaml': ('Count OOM kill events since last check', 'oom_kills', OOM),
}
LAST_CHECK = '2026-12-09 10:00:00'


def _find_task(tasks, name):
    for t in tasks:
        if t.get('name') == name:
            return t
        found = _find_task(t.get('block', []) + t.get('rescue', []), name)
        if found:
            return found
    return None


def probe_script(filename):
    """The probe's shell script, with its one Jinja value (the last_check timestamp) filled in."""
    task = _find_task(yaml.safe_load((HEALTH / filename).read_text()), PROBES[filename][0])
    script = task['ansible.builtin.shell']
    return re.sub(r'\{\{.*?\}\}', LAST_CHECK, script)


@pytest.fixture
def bin_dirs(tmp_path):
    """(stub dir, tool dir): stubs for every probe binary, symlinks to the tools the scripts need."""
    stubs, tools = tmp_path / 'stubs', tmp_path / 'tools'
    stubs.mkdir()
    tools.mkdir()
    for name, text in STUBS.items():
        (stubs / name).write_text(text)
        (stubs / name).chmod(0o755)
    for tool in TOOLS:
        path = shutil.which(tool)
        assert path, tool
        (tools / tool).symlink_to(path)
    return stubs, tools


def scenario_path(tmp_path, bin_dirs, name, absent):
    """PATH for one scenario: its own stub dir without the absent binaries, then the tools."""
    stubs, tools = bin_dirs
    own = tmp_path / ('stubs_' + name)
    own.mkdir(exist_ok=True)
    for stub in stubs.iterdir():
        if stub.name not in absent and not (own / stub.name).exists():
            (own / stub.name).symlink_to(stub)
    return '%s:%s' % (own, tools)


CASES = [(f, s) for f, (_, _, scenarios) in PROBES.items() for s in scenarios]


@pytest.mark.skipif(len(SHELLS) < 2, reason='needs both dash and bash')
@pytest.mark.parametrize('filename, scenario', CASES, ids=['%s-%s' % (f.split('_')[0], s[0]) for f, s in CASES])
def test_probe_script_same_under_dash_and_bash(tmp_path, bin_dirs, filename, scenario):
    name, env, absent, _ = scenario
    script = probe_script(filename)
    outputs = {}
    for shell in SHELLS:
        log = tmp_path / ('calls_%s.log' % shell)
        proc = subprocess.run([shutil.which(shell), '-c', script], capture_output=True, text=True, timeout=30,
                              env=dict(env, PATH=scenario_path(tmp_path, bin_dirs, name, absent), STUB_LOG=str(log)))
        assert 'not found' not in proc.stderr and 'Syntax error' not in proc.stderr, (shell, proc.stderr)
        outputs[shell] = (proc.returncode, proc.stdout, log.read_text() if log.exists() else '')
    assert outputs['dash'] == outputs['bash'], outputs
    rc, out, calls = outputs['dash']
    if name in ('journal_fails', 'list_error', 'hung', 'hung_driver', 'no_ups', 'no_nut'):
        assert rc != 0, out
    else:
        assert rc == 0, out
    if filename.startswith('15_') and name == 'ok':
        assert out == 'dev|sda|ok|0\ndev|nvme0|ok|0\nend|2\n'
        assert '-H -d sat /dev/sda' in calls and '-H -d nvme /dev/nvme0' in calls, calls
    if filename.startswith('15_') and name == 'megaraid':
        assert out == 'dev|0[megaraid,0]|ok|0\nend|1\n'
        assert '-H -d megaraid,0 /dev/bus/0' in calls, calls
    if filename.startswith('1') and filename[:2] in ('12', '13') and name not in ('no_journalctl',):
        assert '--since %s UTC' % LAST_CHECK in calls, calls


def _ansible_playbook():
    local = Path(sys.executable).parent / 'ansible-playbook'
    return str(local) if local.exists() else shutil.which('ansible-playbook')


@pytest.mark.parametrize('filename', list(PROBES))
def test_probe_task_records_the_right_row(tmp_path, bin_dirs, filename):
    """The real task file, run by ansible-playbook with each scenario's PATH: the recorded row."""
    playbook_bin = _ansible_playbook()
    if not playbook_bin:
        pytest.skip('ansible-playbook not installed')
    _, check_name, scenarios = PROBES[filename]
    plays = []
    for name, env, absent, _ in scenarios:
        plays.append({
            'name': name, 'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
            'environment': dict(env, PATH=scenario_path(tmp_path, bin_dirs, name, absent),
                                STUB_LOG=str(tmp_path / ('calls_%s.log' % name))),
            'vars': {'ansible_python_interpreter': sys.executable,
                     'ansible_become': False,  # the probes become root; the stubs need no root
                     'health_journal_errors_max': 5, 'health_oom_kills_max': 1},
            'tasks': [
                {'name': 'Reset', 'ansible.builtin.set_fact': {'host_health_issues': [], 'last_check': LAST_CHECK}},
                {'name': 'Probe', 'ansible.builtin.include_tasks': str(HEALTH / filename)},
                {'name': 'Save', 'ansible.builtin.copy': {
                    'content': '{{ host_health_issues | to_json }}', 'dest': str(tmp_path / ('row_%s.json' % name))}},
            ],
        })
    playbook = tmp_path / 'play.yaml'
    playbook.write_text(json.dumps(plays))
    env = dict(os.environ, ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
               ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false')
    env.pop('ANSIBLE_CONFIG', None)
    inventory = tmp_path / 'hosts'
    inventory.write_text('[unraid]\nlocalhost\n' if filename == '26_ups.yaml' else 'localhost\n')
    proc = subprocess.run([playbook_bin, '-i', str(inventory), str(playbook)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=300, check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    for name, _, _, (status, value, detail) in scenarios:
        rows = json.loads((tmp_path / ('row_%s.json' % name)).read_text())
        assert len(rows) == 1 and rows[0]['check_name'] == check_name, (name, rows)
        row = rows[0]
        assert (row['status'], row['value']) == (status, value), (name, row)
        if detail:
            assert detail in row['detail'], (name, row)
        else:
            assert row['detail'] == '', (name, row)
        if check_name == 'oom_kills' and name == 'kills':
            # plan O4 / D21: the row is split for the pager map, system (java) vs memory cgroup (node)
            parts = {p['part']: p for p in row['parts']}
            assert parts['system']['detail'] == '1 OOM kills — processes: java', row
            assert parts['cgroup']['detail'] == '1 OOM kills — processes: node', row
            assert parts['system']['status'] == parts['cgroup']['status'] == 'critical', row


# ── LR-S1: a hung probe is cut off and the host's other checks still run ──────────────────────────────────────────

def _play2():
    plays = yaml.safe_load((ROOT / 'maintain_health.yaml').read_text())
    return next(p for p in plays if p['name'] == 'Check health — gather per-host metrics')


def test_play2_has_a_task_timeout_and_the_image_check_its_own():
    assert _play2()['timeout'] == 120
    task = _find_task(yaml.safe_load((HEALTH / '14b_docker_image_updates.yaml').read_text()), 'Run image-update check')
    assert task['timeout'] > 120


def test_hung_probe_records_check_error_and_the_run_continues(tmp_path, bin_dirs):
    """A journalctl that never returns: the play-level timeout (as Play 2 sets it, here 3 s) fails the probe task,
    its rescue records check_error, and the next check (ZFS) still runs and records its own row."""
    playbook_bin = _ansible_playbook()
    if not playbook_bin:
        pytest.skip('ansible-playbook not installed')
    stubs, _ = bin_dirs
    (stubs / 'journalctl').write_text('#!/bin/sh\nexec %s 60\n' % shutil.which('sleep'))
    zfs_env = dict(ZFS[0][1])
    play = [{
        'name': 'hung', 'hosts': 'localhost', 'connection': 'local', 'gather_facts': False, 'timeout': 3,
        'environment': dict(zfs_env, PATH=scenario_path(tmp_path, bin_dirs, 'hung', ()),
                            STUB_LOG=str(tmp_path / 'calls.log')),
        'vars': {'ansible_python_interpreter': sys.executable, 'ansible_become': False,
                 'health_journal_errors_max': 5},
        'tasks': [
            {'name': 'Reset', 'ansible.builtin.set_fact': {'host_health_issues': [], 'last_check': LAST_CHECK}},
            {'name': 'Journal', 'ansible.builtin.include_tasks': str(HEALTH / '12_journal_errors.yaml')},
            {'name': 'ZFS', 'ansible.builtin.include_tasks': str(HEALTH / '24_zfs_pool.yaml')},
            {'name': 'Save', 'ansible.builtin.copy': {
                'content': '{{ host_health_issues | to_json }}', 'dest': str(tmp_path / 'rows.json')}},
        ],
    }]
    playbook = tmp_path / 'play.yaml'
    playbook.write_text(json.dumps(play))
    env = dict(os.environ, ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
               ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false')
    env.pop('ANSIBLE_CONFIG', None)
    proc = subprocess.run([playbook_bin, '-i', 'localhost,', str(playbook)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert 'expected time frame' in out or 'timed out' in out.lower(), out
    rows = {r['check_name']: r for r in json.loads((tmp_path / 'rows.json').read_text())}
    assert (rows['journal_errors']['status'], rows['journal_errors']['value']) == ('critical', 'check_error'), rows
    assert (rows['zfs_pool']['status'], rows['zfs_pool']['value']) == ('ok', '2 pool(s) healthy'), rows

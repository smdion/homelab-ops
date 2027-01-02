"""roles/pve_node/tasks/nut_client.yaml in ansible-playbook against a scratch root.

Nothing touches the real /etc or a real UPS: written paths are prefixed with nut_root, PATH holds stubs for dpkg-query,
upsc and systemctl, and a tiny TCP server on 127.0.0.1 answers NUT's LIST CLIENT. Scenarios: a node in sync, a node
whose files differ (dry run: untouched; run: rewritten and nut-monitor restarted), an undecided node, a monitor whose host
key is unknown, and a node that would not notice a power failure.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIG = yaml.safe_load((ROOT / 'group_vars' / 'all' / '72_nut.yaml').read_text())
HAVE_ANSIBLE = shutil.which('ansible-playbook') is not None

STUBS = {
    'dpkg-query': '#!/bin/sh\n[ -n "$STUB_PKG" ] && printf "install ok installed" && exit 0\nexit 1\n',
    'upsc': '#!/bin/sh\necho "upsc $*" >> "$STUB_LOG"\n[ -n "$STUB_UPS" ] && echo OL && exit 0\n'
            'echo "Error: Connection failure" >&2; exit 1\n',
    # Enough of systemctl for ansible.builtin.systemd and `systemctl is-active`.
    'systemctl': r'''#!/bin/sh
echo "systemctl $*" >> "$STUB_LOG"
case "$1" in
  is-active) echo active; exit 0 ;;
  is-enabled) echo enabled; exit 0 ;;
  show) printf 'Id=%s\nLoadState=loaded\nActiveState=active\nSubState=running\nUnitFileState=enabled\n' "$2"; exit 0 ;;
  list-unit-files) echo "$3 enabled"; exit 0 ;;
esac
exit 0
''',
}


class FakeUpsd:
    """Answers LIST CLIENT <ups> with the given client addresses."""

    def __init__(self, clients):
        self.clients = clients
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                data = conn.recv(256).decode()
                ups = data.split()[2] if len(data.split()) > 2 else 'x'
                body = ''.join('CLIENT %s %s\n' % (ups, c) for c in self.clients)
                conn.sendall(('BEGIN LIST CLIENT %s\n%sEND LIST CLIENT %s\n' % (ups, body, ups)).encode())

    def close(self):
        # shutdown() wakes the thread blocked in accept(); close() alone does not, and the next test's socket can
        # reuse this file descriptor, so the old thread would answer for it with the wrong clients.
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


def run(tmp_path, *, mode='netclient', monitor='Liberty@liberty', check=False, clients=('127.0.0.1',), ups=True,
        preexisting=None, shutdown_after=None):
    root = tmp_path / 'root'
    (root / 'etc' / 'nut').mkdir(parents=True)
    for name, text in (preexisting or {}).items():
        (root / 'etc' / 'nut' / name).write_text(text)
        (root / 'etc' / 'nut' / name).chmod(0o640)  # as the nodes have them (nut_conf_mode)
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    for name, text in STUBS.items():
        p = bindir / name
        p.write_text(text)
        p.chmod(0o755)
    log = tmp_path / 'stub.log'
    log.touch()
    server = FakeUpsd(list(clients))
    play = tmp_path / 'play'
    play.mkdir()
    (play / 'roles').symlink_to(ROOT / 'roles')
    me = subprocess.run(['id', '-un'], capture_output=True, text=True).stdout.strip()
    grp = subprocess.run(['id', '-gn'], capture_output=True, text=True).stdout.strip()
    extra = dict(CONFIG)
    extra.update({
        'nut_root': str(root), 'nut_become': False, 'nut_conf_owner': me, 'nut_conf_group': grp, 'nut_server_port': server.port,
        'nut_monitor_password': 'test-secret', 'nut_verify_retries': 1, 'nut_verify_delay': 0,
        'pve_definitions': {'homeone': {'node_ip': '127.0.0.1', 'ups': {'mode': mode, 'monitor': monitor,
                                                                      **({'shutdown_after': shutdown_after} if shutdown_after else {})}}},
        'host_ips': {'liberty': '127.0.0.1'},
    })
    (play / 'vars.json').write_text(json.dumps(extra))
    (play / 'inventory').write_text('homeone ansible_connection=local ansible_python_interpreter=%s\n' % sys.executable)
    (play / 'play.yaml').write_text(
        '- hosts: homeone\n  gather_facts: false\n  tasks:\n'
        '    - ansible.builtin.include_role: {name: pve_node, tasks_from: nut_client}\n')
    # The stubs shadow the real tools; everything else comes from the normal PATH.
    env = dict(os.environ, PATH='%s:%s' % (bindir, os.environ.get('PATH', '')),
               STUB_LOG=str(log), STUB_PKG='1', STUB_UPS='1' if ups else '', ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='0')
    try:
        proc = subprocess.run(['ansible-playbook', '-i', str(play / 'inventory'), str(play / 'play.yaml'),
                               '-e', '@%s' % (play / 'vars.json'), *(['--check'] if check else [])], cwd=play, env=env, capture_output=True, text=True,
                              timeout=240)
    finally:
        server.close()
    return proc, root / 'etc' / 'nut', log.read_text()


def rendered(system='Liberty@127.0.0.1'):
    lines = ['MONITOR %s 1 slaveuser test-secret slave' % system]
    lines += ['%s %s' % (s['key'], s['value']) for s in CONFIG['nut_upsmon_settings']]
    return lines


def body(path):
    return [ln for ln in path.read_text().splitlines() if ln and not ln.startswith('#')]


pytestmark = pytest.mark.skipif(not HAVE_ANSIBLE, reason='ansible-playbook not installed')


def test_the_writes_run_as_root_outside_tests():
    """The first live apply (task 31769) failed with "/etc/nut not writable": the block had no become. The tests run
    without it (scratch root), so the default and the block's use of it are checked here."""
    assert CONFIG['nut_become'] is True
    tasks = yaml.safe_load((ROOT / 'roles/pve_node/tasks/nut_client.yaml').read_text())
    block = next(t for t in tasks if 'block' in t)
    assert block['become'] == '{{ nut_become }}'


def test_config_lists_every_directive_once():
    keys = [s['key'] for s in CONFIG['nut_upsmon_settings']]
    assert len(keys) == len(set(keys))
    assert 'SHUTDOWNCMD' in keys and 'MINSUPPLIES' in keys


OLD = {'nut.conf': 'MODE=netclient\n', 'upsmon.conf': 'MONITOR old\n'}


def test_a_run_writes_both_files_and_restarts(tmp_path):
    proc, etc, log = run(tmp_path, preexisting=OLD)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert body(etc / 'nut.conf') == ['MODE=netclient']
    assert body(etc / 'upsmon.conf') == rendered()
    assert 'restart nut-monitor' in log
    assert 'Follows Liberty@liberty, status OL' in proc.stdout
    assert 'test-secret' not in proc.stdout  # the upsmon.conf task never logs its content


def test_a_dry_run_shows_the_files_and_leaves_them(tmp_path):
    proc, etc, log = run(tmp_path, check=True, preexisting=OLD)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (etc / 'upsmon.conf').read_text() == 'MONITOR old\n'
    assert proc.stdout.count('changed: [homeone]') >= 2
    assert 'restart' not in log


def test_in_sync_node_changes_nothing(tmp_path):
    proc, first, _ = run(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    again = tmp_path / 'again'
    again.mkdir()
    proc2, _, log = run(again, preexisting={n: (first / n).read_text() for n in OLD})
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    assert 'changed=0' in proc2.stdout
    assert 'restart' not in log


def test_early_shutdown_only_where_it_is_asked_for(tmp_path):
    proc, etc, log = run(tmp_path, shutdown_after=120, preexisting=OLD)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert body(etc / 'upsmon.conf') == [*rendered(), 'NOTIFYCMD /sbin/upssched', 'NOTIFYFLAG ONBATT SYSLOG+WALL+EXEC',
                                         'NOTIFYFLAG ONLINE SYSLOG+WALL+EXEC']
    assert body(etc / 'upssched.conf') == [
        'CMDSCRIPT /etc/nut/upssched-cmd', 'PIPEFN /run/nut/upssched.pipe', 'LOCKFN /run/nut/upssched.lock',
        'AT ONBATT * START-TIMER early-shutdown 120', 'AT ONLINE * CANCEL-TIMER early-shutdown']
    script = etc / 'upssched-cmd'
    assert script.stat().st_mode & 0o777 == 0o750
    # Run it with stubs in place of logger and upsmon: only the named timer shuts down
    calls = tmp_path / 'calls'
    for name in ('logger', 'upsmon'):
        (tmp_path / 'bin' / name).write_text('#!/bin/sh\necho "%s $*" >> "%s"\n' % (name, calls))
        (tmp_path / 'bin' / name).chmod(0o755)
    text = script.read_text().replace('/sbin/upsmon', 'upsmon')
    env = dict(os.environ, PATH='%s:%s' % (tmp_path / 'bin', os.environ['PATH']))
    subprocess.run(['sh', '-c', text, 'sh', 'other'], env=env, check=True)
    assert 'upsmon' not in calls.read_text()
    subprocess.run(['sh', '-c', text, 'sh', 'early-shutdown'], env=env, check=True)
    assert calls.read_text().splitlines()[-1] == 'upsmon -c fsd'


def test_without_it_there_is_no_scheduler(tmp_path):
    proc, etc, _ = run(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (etc / 'upssched.conf').exists() and not (etc / 'upssched-cmd').exists()


def test_undecided_node_is_left_alone(tmp_path):
    proc, etc, log = run(tmp_path, mode=None, monitor=None)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not (etc / 'upsmon.conf').exists()
    assert log == ''


def test_unknown_host_key_fails(tmp_path):
    proc, _, log = run(tmp_path, monitor='Liberty@nosuchhost')
    assert proc.returncode != 0
    assert 'must be a host key' in ' '.join(proc.stdout.split())
    assert log == ''


@pytest.mark.parametrize('case, why', [
    ({'clients': ('10.9.9.9',)}, 'the server of Liberty@liberty does not list it as a client'),
    ({'ups': False}, 'the UPS Liberty@liberty cannot be read (Error: Connection failure)'),
])
def test_a_node_that_would_not_notice_a_power_failure_fails(tmp_path, case, why):
    proc, _, _ = run(tmp_path, **case)
    assert proc.returncode != 0
    assert why in proc.stdout

"""Plan B1, restore safety: LR-S18 (an app restore leaves its stack siblings alone), LR-S17 (an AMP restore tests the
archive first and keeps a pre-restore copy until the instance runs) and LR-S20b (only instances that were running
or were restored are started).

The real task files run with ansible-playbook against localhost, as in tests/tasks/test_backup_restore_tasks.py (its Env,
stub docker and tar wrapper are reused). AMP is faked: `sudo` runs the command it is given, `ampinstmgr` and `tmux`
keep instance run states in a JSON file and log every call. Nothing touches a real host.
"""

import getpass
import io
import json
import socket
import sys
import tarfile
import threading
import time

import pytest

from test_backup_restore_tasks import Env, PLAYBOOK_BIN, include, make_tar, playbook_task  # noqa: F401

SUDO = r'''#!/bin/bash
# sudo -u <user> cmd...  -> cmd...      sudo su -l <user> -c 'cmd'  -> bash -c 'cmd'
if [ "$1" = "-u" ]; then shift 2; exec "$@"; fi
if [ "$1" = "su" ]; then shift; [ "$1" = "-l" ] && shift 2; [ "$1" = "-c" ] && exec bash -c "$2"; fi
exec "$@"
'''

AMP = r'''
import json, os, sys
state_file, log = os.environ['AMP_STATE'], os.environ['AMP_LOG']
state = json.load(open(state_file))
cmd, args = (sys.argv[1] if len(sys.argv) > 1 else ''), sys.argv[2:]
open(log, 'a').write(json.dumps([os.path.basename(sys.argv[0]), cmd] + args) + '\n')
if os.path.basename(sys.argv[0]) == 'tmux':
    if cmd == 'kill-server':
        state = {k: False for k in state}
elif cmd == 'list':
    for name, running in state.items():
        print('Instance Name      | %s' % name)
        print('Running            | %s' % ('Yes' if running else 'No'))
elif cmd == 'StopInstance':
    state[args[0]] = False
elif cmd == 'StartInstance':
    if args[0] not in os.environ.get('AMP_FAIL_START', '').split(','):
        state[args[0]] = True
json.dump(state, open(state_file, 'w'))
'''


class AmpEnv(Env):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        (self.bin / 'sudo').write_text(SUDO)
        for name in ('ampinstmgr', 'tmux'):
            (self.bin / name).write_text('#!%s\n%s' % (sys.executable, AMP))
        for name in ('sudo', 'ampinstmgr', 'tmux'):
            (self.bin / name).chmod(0o755)
        self.home = tmp_path / 'amphome'
        (self.home / '.ampdata' / 'instances').mkdir(parents=True)
        self.state = tmp_path / 'amp_state.json'
        self.amp_log = tmp_path / 'amp.log'
        self.env.update(AMP_STATE=str(self.state), AMP_LOG=str(self.amp_log), TAR_PASSTHROUGH='1')

    def instance(self, name, running, content='original'):
        d = self.home / '.ampdata' / 'instances' / name
        d.mkdir(parents=True)
        (d / 'data.txt').write_text(content)
        states = json.loads(self.state.read_text()) if self.state.exists() else {}
        states[name] = running
        self.state.write_text(json.dumps(states))

    def calls(self):
        if not self.amp_log.exists():
            return []
        return [json.loads(line) for line in self.amp_log.read_text().splitlines()]

    def restore(self, archives, port, extra_env=None):
        tasks = [include('tasks/restore/amp_running_instances.yaml'),
                 {'name': 'restore', 'ansible.builtin.include_tasks': 'tasks/restore/restore_single_amp_instance.yaml',
                  'loop': sorted(archives), 'loop_control': {'loop_var': '_amp_instance'}},
                 include('tasks/restore/amp_restore_finish.yaml'),
                 {'ansible.builtin.debug': {'msg': "RESULTS:{{ _amp_restore_results | to_json }}"}}]
        play_vars = {'amp_home': str(self.home), 'amp_user': getpass.getuser(), 'amp_web_port': port,
                     'rsync_timeout_amp': 30, '_restore_archive_map': {k: str(v) for k, v in archives.items()},
                     '_amp_restore_results': [], 'amp_restore_port_timeout': 3, 'amp_restore_stop_delay': 0,
                     'amp_restore_start_retries': 2, 'amp_restore_start_delay': 0}
        rc, out = self.run(tasks, play_vars=play_vars, env=extra_env)
        results = None
        for line in out.splitlines():
            if '"msg": "RESULTS:' in line:
                results = json.loads(json.loads(line.split('"msg": ', 1)[1])[len('RESULTS:'):])
        return rc, out, results


@pytest.fixture
def amp(tmp_path):
    return AmpEnv(tmp_path)


def instance_archive(path, name, content='restored'):
    with tarfile.open(path, 'w:gz') as tar:
        data = content.encode()
        info = tarfile.TarInfo('%s/data.txt' % name)
        info.size = len(data)
        info.mtime = int(time.time())
        tar.addfile(info, io.BytesIO(data))
    return path


class Listener:
    """A TCP listener on a free port, standing in for the AMP panel."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
                conn.close()
            except OSError:
                return


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def started(calls):
    return [c[2] for c in calls if c[1] == 'StartInstance']


def pre_restore_dir(amp):
    d = amp.home / '.ampdata' / '.pre-restore'
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


# ---------------------------------------------------------------------------------------------------------------------
# LR-S17: corrupt archive -> the instance is untouched and the restore fails
# ---------------------------------------------------------------------------------------------------------------------

def test_corrupt_archive_leaves_instance_intact_and_fails(amp, tmp_path):
    amp.instance('Minecraft01', running=True)
    good = instance_archive(tmp_path / 'good.tar.gz', 'Minecraft01')
    corrupt = tmp_path / 'backup_amp_Minecraft01_2026-12-20.tar.gz'
    corrupt.write_bytes(good.read_bytes()[:40])          # a truncated gzip
    panel = Listener()
    rc, out, results = amp.restore({'Minecraft01': corrupt}, panel.port)
    assert rc == 0, out
    assert results[0]['failed'] is True, results
    assert 'corrupt' in results[0]['reason'], results
    data = amp.home / '.ampdata' / 'instances' / 'Minecraft01' / 'data.txt'
    assert data.read_text() == 'original'
    assert ['ampinstmgr', 'StopInstance', 'Minecraft01'] not in amp.calls(), 'the instance was stopped before the test'
    assert pre_restore_dir(amp) == []
    assert 'Minecraft01' in started(amp.calls())        # it was running, so it runs again after the tmux reset


def test_archive_for_another_instance_is_refused(amp, tmp_path):
    amp.instance('Minecraft01', running=False)
    wrong = instance_archive(tmp_path / 'backup_amp_Minecraft01_2026-12-20.tar.gz', 'Valheim01')
    rc, out, results = amp.restore({'Minecraft01': wrong}, free_port())
    assert rc == 0, out
    assert results[0]['failed'] is True and 'expected [Minecraft01]' in results[0]['reason'], results
    assert (amp.home / '.ampdata' / 'instances' / 'Minecraft01' / 'data.txt').read_text() == 'original'
    assert not (amp.home / '.ampdata' / 'instances' / 'Valheim01').exists()


# ---------------------------------------------------------------------------------------------------------------------
# LR-S20b: only instances that were running, or were restored, are started; LR-S17: the copy goes after the check
# ---------------------------------------------------------------------------------------------------------------------

def test_stopped_instance_stays_stopped_and_copy_is_removed(amp, tmp_path):
    amp.instance('Minecraft01', running=True)
    amp.instance('Valheim01', running=False)             # stopped on purpose, not restored
    archive = instance_archive(tmp_path / 'backup_amp_Minecraft01_2026-12-20.tar.gz', 'Minecraft01')
    panel = Listener()
    rc, out, results = amp.restore({'Minecraft01': archive}, panel.port)
    assert rc == 0, out
    assert results[0]['failed'] is False, results
    assert started(amp.calls()) == ['Minecraft01'], amp.calls()
    assert ['ampinstmgr', 'startall'] not in amp.calls()
    assert json.loads(amp.state.read_text())['Valheim01'] is False
    assert (amp.home / '.ampdata' / 'instances' / 'Minecraft01' / 'data.txt').read_text() == 'restored'
    assert pre_restore_dir(amp) == [], 'the pre-restore copy should be gone once the instance runs'


def test_restored_instance_is_started_even_if_it_was_stopped(amp, tmp_path):
    amp.instance('Minecraft01', running=False)
    archive = instance_archive(tmp_path / 'backup_amp_Minecraft01_2026-12-20.tar.gz', 'Minecraft01')
    panel = Listener()
    rc, out, results = amp.restore({'Minecraft01': archive}, panel.port)
    assert rc == 0, out
    assert results[0]['failed'] is False, results
    assert started(amp.calls()) == ['Minecraft01']


@pytest.mark.parametrize('failure', ['panel port closed', 'instance does not start'])
def test_failed_check_puts_the_previous_data_back(amp, tmp_path, failure):
    amp.instance('Minecraft01', running=True)
    archive = instance_archive(tmp_path / 'backup_amp_Minecraft01_2026-12-20.tar.gz', 'Minecraft01')
    if failure == 'panel port closed':
        port, extra_env = free_port(), None
    else:
        port, extra_env = Listener().port, {'AMP_FAIL_START': 'Minecraft01'}
    rc, out, results = amp.restore({'Minecraft01': archive}, port, extra_env)
    assert rc == 0, out
    assert results[0]['failed'] is True and 'previous data was put back' in results[0]['reason'], results
    assert (amp.home / '.ampdata' / 'instances' / 'Minecraft01' / 'data.txt').read_text() == 'original'
    kept = pre_restore_dir(amp)
    assert len(kept) == 1 and kept[0].startswith('Minecraft01.failed-restore-'), kept


# ---------------------------------------------------------------------------------------------------------------------
# LR-S18: restore_app extracts only the app's own paths
# ---------------------------------------------------------------------------------------------------------------------

def _stack_archive(path, entries):
    return make_tar(path, entries)


def test_app_restore_leaves_sibling_apps_unchanged(tmp_path):
    env = Env(tmp_path)
    archive = _stack_archive(tmp_path / 'backup_auth.tar.gz',
                             ['opt/authentik_worker/media/a.png', 'opt/crowdsec/config/local.yaml',
                              'opt/stacks/auth/docker-compose.yaml'])
    sibling = env.root / 'opt' / 'crowdsec' / 'config' / 'local.yaml'
    sibling.parent.mkdir(parents=True)
    sibling.write_text('live sibling content')
    staging = tmp_path / 'staging'
    staging.mkdir()
    rc, out = env.run([include('tasks/restore/restore_appdata.yaml', _restore_archive_path=str(archive),
                               backup_tmp_dir=str(staging), _restore_app_name='authentik',
                               _restore_extract_paths=['/opt/authentik_worker'])],
                      vars_files=['vars/definitions/app_definitions.yaml'])
    assert rc == 0, out
    assert (env.root / 'opt' / 'authentik_worker' / 'media' / 'a.png').exists()
    assert sibling.read_text() == 'live sibling content'
    assert not (env.root / 'opt' / 'stacks').exists()


def test_app_restore_legacy_opt_layout_maps_paths(tmp_path):
    env = Env(tmp_path)
    archive = _stack_archive(tmp_path / 'backup_auth.tar.gz', ['authentik_worker/media/a.png', 'crowdsec/x.yaml'])
    staging = tmp_path / 'staging'
    staging.mkdir()
    rc, out = env.run([include('tasks/restore/restore_appdata.yaml', _restore_archive_path=str(archive),
                               backup_tmp_dir=str(staging), _restore_app_name='authentik',
                               _restore_extract_paths=['/opt/authentik_worker'])],
                      vars_files=['vars/definitions/app_definitions.yaml'])
    assert rc == 0, out
    assert (env.root / 'opt' / 'authentik_worker' / 'media' / 'a.png').exists()
    assert not (env.root / 'opt' / 'crowdsec').exists()


def test_app_restore_fails_when_its_path_is_not_in_the_archive(tmp_path):
    env = Env(tmp_path)
    archive = _stack_archive(tmp_path / 'backup_auth.tar.gz', ['opt/crowdsec/config/local.yaml'])
    staging = tmp_path / 'staging'
    staging.mkdir()
    rc, out = env.run([include('tasks/restore/restore_appdata.yaml', _restore_archive_path=str(archive),
                               backup_tmp_dir=str(staging), _restore_app_name='authentik',
                               _restore_extract_paths=['/opt/authentik_worker'])],
                      vars_files=['vars/definitions/app_definitions.yaml'])
    assert rc != 0
    assert 'not in the archive' in out, out
    assert not any(p.is_file() for p in env.root.rglob('*'))


def test_restore_app_passes_only_the_app_paths():
    task = playbook_task('restore_app.yaml', 'Restore appdata')
    assert '_restore_extract_paths' in task['vars']
    assert 'restore_whole_stack' in task['vars']['_restore_extract_paths']
    discover = playbook_task('restore_app.yaml', "Discover the app's backup paths from its container labels — "
                                                 "{{ restore_app }}")
    assert 'homelab.restore.app={{ restore_app }}' in discover['ansible.builtin.shell']
    assert 'homelab.backup.paths' in discover['ansible.builtin.shell']

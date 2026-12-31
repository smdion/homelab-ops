"""Offsite sync guards (plan B2: LR-S20c, LR-S21, remediation #16), run with ansible-playbook against localhost.

The real tasks are read out of backup_offsite.yaml / backup_offline.yaml and run in a throw-away play. Nothing
reaches B2, restic, rclone or Home Assistant:
  - `docker` is a stub that plays restic (snapshots / init / backup / forget) and the rclone lifecycle call, and
    logs every call; `rclone` is a stub that logs every call. The restic "snapshots" exit code comes from
    RESTIC_SNAPSHOTS_RC, so a missing repository (10) and another error (1) can both be played.
  - The shares are scratch directories; `du` and `find` run for real on them.
  - Home Assistant is a local HTTP server that answers 500.
"""

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _tool(name):
    local = Path(sys.executable).parent / name
    return str(local) if local.exists() else shutil.which(name)


PLAYBOOK_BIN = _tool('ansible-playbook')
pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

DOCKER_STUB = r'''
import json, os, sys
args = sys.argv[1:]
with open(os.environ['STUB_LOG'], 'a') as f:
    f.write(json.dumps(['docker'] + args) + '\n')
if 'lifecycle' in args:
    print(json.dumps([{'daysFromHidingToDeleting': 30, 'daysFromUploadingToHiding': None, 'fileNamePrefix': ''}]))
    sys.exit(0)
if 'snapshots' in args:
    sys.exit(int(os.environ.get('RESTIC_SNAPSHOTS_RC', '0')))
if 'backup' in args:
    print(json.dumps({'message_type': 'summary', 'data_added': 1048576, 'files_new': 1, 'files_changed': 0,
                      'snapshot_id': 'abcdef1234567890'}))
sys.exit(0)
'''

RCLONE_STUB = r'''
import json, os, sys
with open(os.environ['STUB_LOG'], 'a') as f:
    f.write(json.dumps(['rclone'] + sys.argv[1:]) + '\n')
sys.exit(0)
'''


def _playbook_play(playbook, index):
    return yaml.safe_load((ROOT / playbook).read_text())[index]


def _find(tasks, name):
    for t in tasks or []:
        if t.get('name') == name:
            return t
        for key in ('block', 'rescue', 'always'):
            hit = _find(t.get(key), name)
            if hit:
                return hit
    return None


class Env:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.dir = tmp_path / 'play'
        self.dir.mkdir()
        for name in ('tasks', 'vars', 'filter_plugins'):
            (self.dir / name).symlink_to(ROOT / name)
        self.bin = tmp_path / 'bin'
        self.bin.mkdir()
        for name, text in (('docker', DOCKER_STUB), ('rclone', RCLONE_STUB)):
            p = self.bin / name
            p.write_text('#!%s\n%s' % (sys.executable, text))
            p.chmod(0o755)
        self.log = tmp_path / 'calls.log'
        self.shares = tmp_path / 'shares'
        self.shares.mkdir()
        self.result = tmp_path / 'result.json'
        self.inventory = tmp_path / 'inventory.ini'
        self.inventory.write_text('localhost ansible_connection=local ansible_python_interpreter=%s\n' % sys.executable)
        self.env = dict(os.environ, PATH='%s:%s' % (self.bin, os.environ.get('PATH', '')), STUB_LOG=str(self.log),
                        ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
                        ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false',
                        ANSIBLE_FILTER_PLUGINS=str(ROOT / 'filter_plugins'))
        self.env.pop('ANSIBLE_CONFIG', None)

    def share(self, name, files=0, size=0):
        d = self.shares / name
        d.mkdir()
        for i in range(files):
            (d / ('f%d' % i)).write_bytes(b'x' * size)
        return d

    def symlinked_share(self, name, files=0, size=0):
        """A share that is a relative symlink into a pool, as on unRAID (/mnt/user/Photos -> ../cache/Photos)."""
        pool = self.tmp / 'cache' / name
        pool.mkdir(parents=True)
        for i in range(files):
            (pool / ('f%d' % i)).write_bytes(b'x' * size)
        (self.shares / name).symlink_to(os.path.relpath(pool, self.shares))
        return pool

    def run_offsite(self, method, floors, extra_env=None, extra_vars=None, check=False):
        """The real outer block of backup_offsite.yaml Play 2 (floors, restic, rclone, lifecycle) with its rescue."""
        play = _playbook_play('backup_offsite.yaml', 1)
        outer = next(t for t in play['tasks'] if 'block' in t and 'rescue' in t)
        pvars = {k: v for k, v in play['vars'].items()}
        pvars.update({
            'offsite_method': method, '_no_log': False, '_restic_backup_timeout': 60,
            '_is_docker_run': False, '_restic_image': 'restic/restic:test', '_rclone_image': 'rclone/rclone:test',
            'backup_definitions': {'src_base_path': str(self.shares) + '/', 'shares': sorted(os.listdir(self.shares)),
                                   'exclude': [], 'floors': floors},
            'offsite_restic_cache_dir': str(self.shares) + '/Backup/.restic-cache',
            'vault_b2_account_id': 'id', 'vault_b2_application_key': 'key', 'vault_b2_bucket_name': 'bucket',
            'vault_restic_repository': 's3:example/repo', 'vault_restic_password': 'pw',
            'restic_keep_weekly': 4, 'restic_keep_monthly': 6, 'b2_days_from_hiding_to_deleting': 30,
        })
        pvars.update(extra_vars or {})
        tasks = [
            {'name': 'init', 'ansible.builtin.set_fact': {'sync_failed': False, '_restic_summary': {}}},
            {'block': outer['block'], 'rescue': [{'ansible.builtin.set_fact': {'sync_failed': True}}]},
            {'name': 'record', 'check_mode': False, 'ansible.builtin.copy': {
                'dest': str(self.result),
                'content': "{{ {'sync_failed': sync_failed, 'violations': _share_floor_violations | default([]),"
                           " 'stats': _share_floor_stats | default({})} | to_json }}"}},
        ]
        path = self.dir / 'play.yaml'
        path.write_text(yaml.safe_dump([{'name': 't', 'hosts': 'localhost', 'gather_facts': False,
                                         'vars': pvars, 'tasks': tasks}], sort_keys=False))
        proc = subprocess.run([PLAYBOOK_BIN, '-i', str(self.inventory), str(path), '-e', '{"ansible_become": false}',
                               *(['--check'] if check else [])],
                              cwd=self.dir, env=dict(self.env, **(extra_env or {})), capture_output=True, text=True,
                              timeout=300, check=False)
        result = json.loads(self.result.read_text()) if self.result.exists() else None
        return proc, result

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def restic_verbs(self):
        verbs = ('snapshots', 'init', 'backup', 'forget')
        return [next(a for a in c if a in verbs) for c in self.calls() if c[0] == 'docker' and set(c) & set(verbs)]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


FLOORS = {'default': {'min_entries': 1, 'min_gib': 0}}


def test_restic_empty_share_means_no_backup_no_forget_and_a_failed_run(env):
    env.share('Backup', files=3, size=10)
    env.share('Photos')                                   # empty: below min_entries 1
    proc, result = env.run_offsite('restic', FLOORS)
    assert result is not None, proc.stdout + proc.stderr
    assert result['sync_failed'] is True
    assert result['violations'] == ['Photos: 0 entries (< 1)']
    assert env.calls() == []          # nothing ran: no snapshots probe, no backup, no forget, no lifecycle call


def test_restic_healthy_shares_back_up_then_forget(env):
    env.share('Backup', files=3, size=10)
    env.share('Data', files=2, size=10)
    proc, result = env.run_offsite('restic', FLOORS)
    assert (result['sync_failed'], result['violations']) == (False, []), proc.stdout + proc.stderr
    assert env.restic_verbs() == ['snapshots', 'backup', 'forget']


def test_size_floor_trips_and_skip_lets_one_share_through(env):
    env.share('Backup', files=1, size=10)
    proc, result = env.run_offsite('restic', {'default': {'min_entries': 1}, 'Backup': {'min_gib': 1}})
    assert result['sync_failed'] is True and result['violations'][0].startswith('Backup: 0.0 GiB (< 1 GiB)')
    assert 'backup' not in env.restic_verbs()
    env.log.unlink(missing_ok=True)
    env.result.unlink()
    proc, result = env.run_offsite('restic', {'default': {'min_entries': 1}, 'Backup': {'min_gib': 1}},
                                   extra_vars={'offsite_floor_skip': 'Backup'})
    assert (result['sync_failed'], result['violations']) == (False, []), proc.stdout + proc.stderr
    assert 'backup' in env.restic_verbs()


def test_symlinked_share_is_measured_at_its_target(env):
    # unRAID: /mnt/user/Photos -> ../cache/Photos. Measuring the link itself gave 0 entries / 25 KB.
    env.symlinked_share('Photos', files=5, size=2048)
    proc, result = env.run_offsite('restic', {'default': {'min_entries': 5}})
    assert result is not None, proc.stdout + proc.stderr
    assert result['stats']['Photos']['entries'] == 5, result
    assert result['stats']['Photos']['bytes'] >= 5 * 2048, result
    assert (result['sync_failed'], result['violations']) == (False, []), proc.stdout + proc.stderr
    assert 'backup' in env.restic_verbs()


def test_symlinked_share_with_an_empty_target_still_trips(env):
    env.share('Backup', files=1, size=10)
    env.symlinked_share('Photos')
    proc, result = env.run_offsite('restic', FLOORS)
    assert result['sync_failed'] is True
    assert result['violations'] == ['Photos: 0 entries (< 1)']
    assert env.calls() == []


def test_restic_init_only_when_the_repository_is_missing(env):
    env.share('Backup', files=1, size=10)
    proc, result = env.run_offsite('restic', FLOORS, extra_env={'RESTIC_SNAPSHOTS_RC': '10'})
    assert result['sync_failed'] is False, proc.stdout + proc.stderr
    assert env.restic_verbs() == ['snapshots', 'init', 'backup', 'forget']


def test_restic_other_repository_error_never_inits_or_backs_up(env):
    env.share('Backup', files=1, size=10)
    proc, result = env.run_offsite('restic', FLOORS, extra_env={'RESTIC_SNAPSHOTS_RC': '1'})
    assert result['sync_failed'] is True
    assert env.restic_verbs() == ['snapshots']


def test_restic_cache_inside_a_share_is_excluded(env):
    env.share('Backup', files=1, size=10)
    proc, result = env.run_offsite('restic', FLOORS)
    backup = next(c for c in env.calls() if c[0] == 'docker' and 'backup' in c)
    assert '/data/Backup/.restic-cache' in backup, backup


def test_rclone_empty_share_means_no_sync(env):
    env.share('Backup', files=1, size=10)
    env.share('Photos')
    proc, result = env.run_offsite('rclone', FLOORS)
    assert result['sync_failed'] is True
    assert not [c for c in env.calls() if c[:2] == ['rclone', 'sync']]


def test_rclone_healthy_shares_sync_with_the_cache_excluded(env):
    env.share('Backup', files=1, size=10)
    proc, result = env.run_offsite('rclone', FLOORS)
    assert result['sync_failed'] is False, proc.stdout + proc.stderr
    syncs = [c for c in env.calls() if c[:2] == ['rclone', 'sync']]
    assert len(syncs) == 1 and '/.restic-cache/**' in syncs[0], syncs


def test_a_dry_run_compares_and_sends_nothing(env):
    env.share('Backup', files=2, size=10)
    proc, result = env.run_offsite('restic', FLOORS, check=True)
    assert result['sync_failed'] is False, proc.stdout + proc.stderr
    assert env.restic_verbs() == ['snapshots', 'backup']
    snapshots, backup = [c for c in env.calls() if {'snapshots', 'backup'} & set(c)]
    assert '--no-lock' in snapshots and '--dry-run' in backup
    assert 'daysFromHidingToDeleting' not in str(env.calls())      # the bucket rule is read, not set


def test_a_dry_run_without_a_repository_creates_none(env):
    env.share('Backup', files=1, size=10)
    proc, result = env.run_offsite('restic', FLOORS, extra_env={'RESTIC_SNAPSHOTS_RC': '10'}, check=True)
    assert env.restic_verbs() == ['snapshots'], proc.stdout + proc.stderr


def test_a_dry_run_with_rclone_sends_nothing(env):
    env.share('Backup', files=1, size=10)
    proc, result = env.run_offsite('rclone', FLOORS, check=True)
    assert result['sync_failed'] is False, proc.stdout + proc.stderr
    sync, = [c for c in env.calls() if c[:2] == ['rclone', 'sync']]
    assert '--dry-run' in sync


def test_a_real_run_has_no_dry_run_flags(env):
    env.share('Backup', files=1, size=10)
    for method in ('restic', 'rclone'):
        env.run_offsite(method, FLOORS)
    calls = [a for c in env.calls() for a in c]
    assert 'backup' in calls and 'sync' in calls and '--dry-run' not in calls and '--no-lock' not in calls


class _Ha500(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 (http.server naming)
        self.send_response(500)
        self.end_headers()
        self.wfile.write(b'{"message": "boom"}')

    def log_message(self, *args):
        pass


def test_ha_500_in_backup_offline_always_still_reaches_the_next_steps(env):
    server = http.server.HTTPServer(('127.0.0.1', 0), _Ha500)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        task = None
        for p in yaml.safe_load((ROOT / 'backup_offline.yaml').read_text()):
            for section in ('tasks', 'post_tasks'):
                task = task or _find(p.get(section), 'Shutdown Synology via Home Assistant')
        assert task, 'HA shutdown task not found'
        task = dict(task)
        task.pop('delegate_to', None)
        tasks = [task, {'name': 'after HA', 'ansible.builtin.copy': {'dest': str(env.result), 'content': 'reached'}}]
        pvars = {'vault_ha_url': 'http://127.0.0.1:%d' % server.server_port, 'vault_ha_bearer_token': 't',
                 'vault_ha_shutdown_button': 'button.x', '_no_log': False, '_synology_off': True}
        path = env.dir / 'ha.yaml'
        path.write_text(yaml.safe_dump([{'name': 'ha', 'hosts': 'localhost', 'gather_facts': False,
                                         'vars': pvars, 'tasks': tasks}], sort_keys=False))
        proc = subprocess.run([PLAYBOOK_BIN, '-i', str(env.inventory), str(path)], cwd=env.dir, env=env.env,
                              capture_output=True, text=True, timeout=120, check=False)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert env.result.read_text() == 'reached'
    finally:
        server.shutdown()

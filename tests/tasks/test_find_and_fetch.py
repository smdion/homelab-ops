"""tasks/restore/find_run.yaml and fetch_backup.yaml, run with ansible-playbook on scratch folders."""
import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest

from test_backup_restore_tasks import Env, PLAYBOOK_BIN, debug, include  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import backup_names as bn      # noqa: E402

pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN or not shutil.which('rsync'),
                                reason='ansible-playbook or rsync not installed')
EPOCH = 1798876800
PARTS = [{'kind': 'appdata', 'name': 'auth', 'host': 'core'}, {'kind': 'database', 'name': 'postgres.authentik', 'host': ''}]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def share(tmp_path, epoch, parts):
    base = tmp_path / 'backup'
    for part in parts:
        path = Path(bn.backup_path(base, bn.backup_name('core', part['kind'], part['name'], epoch)))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(part['name'])
    path = Path(bn.backup_path(base, bn.backup_name('core', 'manifest', 'docker_stacks', epoch)))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(bn.backup_manifest(base, 'core', 'docker_stacks', epoch)))
    return base


def test_find_run_names_the_files_and_what_is_newer(env, tmp_path):
    share(tmp_path, EPOCH, PARTS)
    base = share(tmp_path, EPOCH + 86400, PARTS[1:])
    rc, out = env.run([include('tasks/restore/find_run.yaml', _run_parts=PARTS, _run_for='authentik'),
                       debug('DUMP={{ _run.files.database.authentik.path | basename }}')],
                      play_vars={'backup_base_dir': str(base)})
    assert rc == 0, out
    stamp, later = bn.backup_stamp(EPOCH), bn.backup_stamp(EPOCH + 86400)
    assert 'authentik from the backup run of ' + stamp in out, out
    assert 'DUMP=core_database_postgres.authentik_%s.sql.gz' % stamp in out, out
    assert 'A later run also holds database postgres.authentik: ' + later in out, out


@pytest.mark.parametrize('date', ['', '2027-01-03'])
def test_find_run_refuses_a_mix(env, tmp_path, date):
    base = share(tmp_path, EPOCH + 86400, PARTS[1:])                       # a nightly dump, no files
    rc, out = env.run([include('tasks/restore/find_run.yaml', _run_parts=PARTS, _run_for='authentik')],
                      play_vars={'backup_base_dir': str(base)}, extra={'restore_date': date} if date else None)
    assert rc != 0 and 'holds everything authentik needs (appdata auth, database postgres.authentik)' in out, out
    assert 'no appdata auth' in out and 'Nothing was changed' in out, out
    assert ('run of 2027-01-03 holds' in out) is bool(date), out


def fetch(env, tmp_path, sha256, broken_rsync=False):
    source, target = tmp_path / 'archive.tar.gz', tmp_path / 'run' / 'restore.tar.gz'
    source.write_bytes(b'archive')
    source.chmod(0o644)
    target.parent.mkdir()
    if broken_rsync:
        (env.bin / 'rsync').write_text('#!/bin/sh\nexit 30\n')                # 30: timeout in data send/receive
        (env.bin / 'rsync').chmod(0o755)
    rc, out = env.run([include('tasks/restore/fetch_backup.yaml', _fetch_file=str(source), _fetch_to=str(target),
                               _fetch_sha256=sha256)])
    return rc, out, target


@pytest.mark.parametrize('broken_rsync', [False, True])
def test_fetch_is_private_and_survives_a_stalled_rsync(env, tmp_path, broken_rsync):
    rc, out, target = fetch(env, tmp_path, hashlib.sha256(b'archive').hexdigest(), broken_rsync)
    assert rc == 0, out
    assert target.read_bytes() == b'archive' and target.stat().st_mode & 0o777 == 0o600
    assert ('it stalled' in out) is broken_rsync, out


def test_fetch_refuses_another_file(env, tmp_path):
    rc, out, _ = fetch(env, tmp_path, 'f' * 64)
    assert rc != 0 and 'the checksum differs from the manifest' in out, out

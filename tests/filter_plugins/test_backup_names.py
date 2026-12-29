"""filter_plugins/backup_names.py: every backup name is built and read by it."""

import os
import time

import backup
import backup_names as bn
import pytest

EPOCH = 1798358400          # 2026-12-27 08:00 UTC


@pytest.fixture(autouse=True)
def utc(monkeypatch):
    """As under Semaphore: the playbooks run in UTC. The names must be in local time all the same."""
    monkeypatch.setenv('TZ', 'UTC')
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def touch(path, age_days=0.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('x')
    t = time.time() - age_days * 86400
    os.utime(path, (t, t))
    return str(path)


@pytest.mark.parametrize('args,want', [
    (('core.example.lan', 'appdata', 'infra', EPOCH), 'core_appdata_infra_2026-12-27_020000.tar.gz'),
    (('Core', 'database', 'postgres.dev_ledgr', str(EPOCH)), 'core_database_postgres.dev_ledgr_2026-12-27_020000.sql.gz'),
    (('unvr.example.lan', 'Config', 'unifi_protect', EPOCH, 'zip'), 'unvr_config_unifi_protect_2026-12-27_020000.zip'),
    (('amp', 'game', 'Icarus01', EPOCH), 'amp_game_Icarus01_2026-12-27_020000.tar.gz'),
])
def test_name_and_round_trip(args, want):
    name = bn.backup_name(*args)
    assert name == want                                   # bn.TIMEZONE, not UTC
    p = bn.backup_parse(name)
    assert (p['kind'], p['name']) == (args[1].lower(), args[2])
    path = bn.backup_path('/backup', name)
    assert path == '/backup/%s/%s/%s' % (p['host'], p['kind'], name)
    assert bn.backup_parse(path) == p


@pytest.mark.parametrize('path,want', [
    ('/backup/core/appdata/core_appdata_infra_2026-12-27_020315.tar.gz', '2026-12-27 02:03'),
    ('amp_game_Icarus01_2026-12-27_020000.tar.gz', '2026-12-27 02:00'),
    ('/backup/old_2026-12-27.tar.gz', 'old_2026-12-27.tar.gz'), ('unknown', 'unknown'),
])
def test_when_for_alerts(path, want):
    assert bn.backup_when(path) == want


@pytest.mark.parametrize('args', [
    ('10.0.0.5', 'appdata', 'infra', EPOCH), ('', 'appdata', 'infra', EPOCH), ('fe80::1', 'appdata', 'x', EPOCH),
    ('core', 'stuff', 'infra', EPOCH), ('core', 'appdata', '../x', EPOCH), ('core', 'appdata', '', EPOCH),
    ('core', 'appdata', 'infra', 0), ('core', 'appdata', 'infra', EPOCH, 'zip'),
])
def test_bad_names_are_refused(args):
    with pytest.raises(ValueError):
        bn.backup_name(*args)


@pytest.mark.parametrize('name', ['.offsite-canary', 'notes.txt', 'core_appdata_infra_2026-12-27.tar.gz',
                                  'core_other_infra_2026-12-27_020000.tar.gz', 'backup_auth_appdata_2026-12-01.tar.gz',
                                  'core_appdata_infra_2026-12-27_020000.tar.gz.partial'])
def test_other_files_are_ignored(name):
    assert bn.backup_parse('/backup/x/' + name) is None
    with pytest.raises(ValueError):
        bn.backup_path('/backup', name)


def test_files_newest_first(tmp_path):
    old = touch(tmp_path / 'core' / 'appdata' / 'core_appdata_auth_2026-12-20_020000.tar.gz', 7)
    new = touch(tmp_path / 'core' / 'appdata' / 'core_appdata_auth_2026-12-27_020000.tar.gz', 0.5)
    touch(tmp_path / 'tmp' / 'core_appdata_auth_2026-12-28_020000.tar.gz')          # a working folder: never a backup
    touch(tmp_path / 'dev' / 'appdata' / 'core_appdata_auth_2026-12-28_020000.tar.gz')      # in another host's folder
    assert [f['path'] for f in bn.backup_files(tmp_path, 'appdata', 'auth', host='core.example.lan')] == [new, old]
    assert bn.backup_latest(tmp_path, 'appdata', 'auth', date='2026-12-20') == old
    assert bn.backup_latest(tmp_path, 'appdata', 'auth', before=time.time() - 86400) == old
    assert bn.backup_latest(tmp_path, 'appdata', 'vpn') == ''
    assert bn.backup_files(tmp_path / 'absent', 'appdata') == []


def test_two_hosts_with_the_same_stack_stay_apart(tmp_path):
    # core, apps and dev all run infra; the old layout kept only the last one written
    core = touch(tmp_path / 'core' / 'appdata' / 'core_appdata_infra_2026-12-27_020000.tar.gz', 1)
    dev = touch(tmp_path / 'dev' / 'appdata' / 'dev_appdata_infra_2026-12-27_021500.tar.gz', 0)
    assert bn.backup_latest(tmp_path, 'appdata', 'infra', host='core') == core
    assert bn.backup_latest(tmp_path, 'appdata', 'infra') == dev
    assert bn.backup_latest(tmp_path, 'appdata', 'infra', host='apps') == ''        # never another host's archive


def test_similar_names_do_not_match(tmp_path):
    touch(tmp_path / 'core' / 'database' / 'core_database_postgres.ledgrdemo_2026-12-27_020000.sql.gz')
    touch(tmp_path / 'core' / 'database' / 'core_database_postgres.dev_ledgr_2026-12-27_020000.sql.gz')
    assert bn.backup_files(tmp_path, 'database', 'ledgr') == []
    assert len(bn.backup_files(tmp_path, 'database', 'dev_ledgr')) == 1


def test_database_by_server(tmp_path):
    a = touch(tmp_path / 'core' / 'database' / 'core_database_postgres.app_2026-12-27_020000.sql.gz', 1)
    b = touch(tmp_path / 'nas' / 'database' / 'nas_database_postgres-immich.app_2026-12-27_020000.sql.gz', 0)
    assert [f['path'] for f in bn.backup_files(tmp_path, 'database', 'app', server='postgres')] == [a]
    assert bn.backup_latest(tmp_path, 'database', 'app') == b
    assert bn.backup_latest_each(tmp_path, ['app', 'none'], 'database', server='postgres') == [
        {'item': 'app', 'stdout': a}, {'item': 'none', 'stdout': ''}]


def test_manifest_lists_the_run_and_nothing_else(tmp_path):
    """The run's own files, also a dump taken from another host; not other runs, working folders or older manifests."""
    archive = 'core_appdata_auth_2026-12-27_020000.tar.gz'
    dump = 'nas_database_postgres-immich.immich_2026-12-27_020000.sql.gz'
    for host, kind, name in (('core', 'appdata', archive), ('nas', 'database', dump),
                             ('core', 'appdata', 'core_appdata_auth_2026-12-20_020000.tar.gz'),
                             ('core', 'appdata', 'core_appdata_vpn_2026-12-27_020000.tar.gz.partial'),
                             ('core', 'manifest', 'core_manifest_docker_stacks_2026-12-27_020000.json')):
        touch(tmp_path / host / kind / name)
    touch(tmp_path / 'tmp' / archive)
    rows = [{'file': archive, 'failed': True, 'paths': ['/opt/auth'], 'missing': ['/opt/gone']},
            {'file_name': dump, 'backup_rc': 0},
            {'file_name': 'core_database_postgres.mealie_2026-12-27_020000.sql.gz', 'backup_rc': 1}]
    m = bn.backup_manifest(tmp_path, 'core.example.lan', 'docker_stacks', EPOCH, '2026-12-27_010000', rows)
    x = '2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881'          # sha256 of the content, "x"
    assert m == {
        'format': 1, 'run': '2026-12-27_010000', 'stamp': '2026-12-27_020000', 'host': 'core', 'job': 'docker_stacks',
        'complete': False, 'failed': ['auth', 'postgres.mealie'],
        'files': [{'file': archive, 'host': 'core', 'kind': 'appdata', 'name': 'auth', 'size': 1, 'sha256': x,
                   'paths': ['/opt/auth'], 'missing': ['/opt/gone']},
                  {'file': dump, 'host': 'nas', 'kind': 'database', 'name': 'postgres-immich.immich', 'size': 1, 'sha256': x}]}
    empty = bn.backup_manifest(tmp_path, 'core', 'docker_stacks', EPOCH + 1)
    assert (empty['files'], empty['complete'], empty['run']) == ([], True, '2026-12-27_020001')


def test_retention_groups_follow_the_names():
    """backup_offline.yaml keeps the newest copies of each group: one per host, kind and name."""
    def group(*args):
        return backup.backup_retention_group(bn.backup_path('/b', bn.backup_name(*args)))
    base = group('core', 'database', 'postgres.ledgr', EPOCH)
    assert group('core', 'database', 'postgres.ledgr', EPOCH + 999999) == base
    assert base not in (group('core', 'database', 'postgres.dev_ledgr', EPOCH), group('dev', 'database', 'postgres.ledgr', EPOCH))

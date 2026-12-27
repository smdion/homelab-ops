"""filter_plugins/backup_names.py: every backup name is built and read by it, under the new and the old naming."""

import os
import time

import backup
import backup_names as bn
import pytest

EPOCH = 1798358400          # 2026-12-27 08:00 UTC


@pytest.fixture(autouse=True)
def chicago(monkeypatch):
    monkeypatch.setenv('TZ', 'America/Chicago')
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
    assert name == want                                   # local time of the controller, not UTC
    p = bn.backup_parse(name)
    assert (p['kind'], p['name'], p['legacy']) == (args[1].lower(), args[2], False)
    path = bn.backup_path('/backup', name)
    assert path == '/backup/%s/%s/%s' % (p['host'], p['kind'], name)
    assert bn.backup_parse(path) == p


@pytest.mark.parametrize('args', [
    ('10.0.0.5', 'appdata', 'infra', EPOCH), ('', 'appdata', 'infra', EPOCH), ('fe80::1', 'appdata', 'x', EPOCH),
    ('core', 'stuff', 'infra', EPOCH), ('core', 'appdata', '../x', EPOCH), ('core', 'appdata', '', EPOCH),
    ('core', 'appdata', 'infra', 0), ('core', 'appdata', 'infra', EPOCH, 'zip'),
])
def test_bad_names_are_refused(args):
    with pytest.raises(ValueError):
        bn.backup_name(*args)


@pytest.mark.parametrize('path,want', [
    ('auth/backup_auth_appdata_2026-12-01.tar.gz', ('', 'appdata', 'auth')),
    ('auth/backup_auth_2026-12-01.versions.txt', ('', 'images', 'auth')),
    ('nas.example.lan/backup_nas.example.lan_appdata_2026-12-01.tar.gz', ('nas', 'appdata', 'docker_run')),
    ('nas.example.lan/backup_nas.example.lan_config_2026-12-01.tar.gz', ('nas', 'config', '')),
    ('nas.example.lan/backup_nas.example.lan_2026-12-01.versions.txt', ('nas', 'images', 'docker_run')),
    ('unvr.example.lan/backup_unvr.example.lan_config_2026-12-01.zip', ('unvr', 'config', '')),
    ('amp.example.lan/backup_amp_My_Game01_config_2026-12-01.tar.gz', ('amp', 'game', 'My_Game01')),
    ('amp.example.lan/backup_amp_Game01_2026-12-01.tar.gz', ('amp', 'game', 'Game01')),
    ('amp.example.lan/amp_instances_2026-12-01.json', ('amp', 'inventory', 'amp_registry')),
    ('amp.example.lan/amp_instance_inventory_2026-12-01.json', ('amp', 'inventory', 'amp_instances')),
    ('databases/backup_dev_ledgr_2026-12-01.sql.gz', ('', 'database', 'dev_ledgr')),
    ('databases/backup_databases_appdata_2026-12-01.tar.gz', ('', 'appdata', 'databases')),
    ('databases/pg_roles_postgres-immich_2026-12-01.sql.gz', ('', 'dbroles', 'postgres-immich')),
    ('databases/grants_2026-12-01.sql.gz', ('', 'dbroles', 'mariadb')),
])
def test_legacy_names(path, want):
    p = bn.backup_parse('/backup/' + path)
    assert (p['host'], p['kind'], p['name'], p['legacy']) == want + (True,)
    with pytest.raises(ValueError):
        bn.backup_path('/backup', os.path.basename(path))      # nothing new is written under an old name


@pytest.mark.parametrize('name', ['.offsite-canary', 'notes.txt', 'core_appdata_infra_2026-12-27.tar.gz',
                                  'core_other_infra_2026-12-27_020000.tar.gz', 'backup_auth.tar.gz'])
def test_other_files_are_ignored(name):
    assert bn.backup_parse('/backup/x/' + name) is None


def test_files_newest_first_over_both_layouts(tmp_path):
    old = touch(tmp_path / 'auth' / 'backup_auth_appdata_2026-12-20.tar.gz', 7)
    new = touch(tmp_path / 'core' / 'appdata' / 'core_appdata_auth_2026-12-27_020000.tar.gz', 0.5)
    touch(tmp_path / 'tmp' / 'core_appdata_auth_2026-12-28_020000.tar.gz')          # verify staging: never a backup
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
    touch(tmp_path / 'databases' / 'backup_ledgrdemo_2026-12-20.sql.gz')
    touch(tmp_path / 'databases' / 'backup_dev_ledgr_2026-12-20.sql.gz')
    touch(tmp_path / 'core' / 'database' / 'core_database_postgres.dev_ledgr_2026-12-27_020000.sql.gz')
    touch(tmp_path / 'nas.example.lan' / 'backup_nas.example.lan_appdata_2026-12-20.tar.gz')
    assert bn.backup_files(tmp_path, 'database', 'ledgr') == []
    assert bn.backup_files(tmp_path, 'appdata', 'auth') == []


def test_database_by_server(tmp_path):
    a = touch(tmp_path / 'core' / 'database' / 'core_database_postgres.app_2026-12-27_020000.sql.gz', 1)
    b = touch(tmp_path / 'nas' / 'database' / 'nas_database_postgres-immich.app_2026-12-27_020000.sql.gz', 0)
    legacy = touch(tmp_path / 'databases' / 'backup_app_2026-12-20.sql.gz', 7)
    assert [f['path'] for f in bn.backup_files(tmp_path, 'database', 'app', server='postgres')] == [a, legacy]
    assert bn.backup_latest(tmp_path, 'database', 'app') == b
    assert bn.backup_latest_each(tmp_path, ['app', 'none'], 'database', server='postgres') == [
        {'item': 'app', 'stdout': a}, {'item': 'none', 'stdout': ''}]


# ── Age-out of the old names (backup_offline.yaml) ─────────────────────────────────────────────────────────────────

def _prune(tmp_path, now_files, keep=4):
    """Paths backup_offline.yaml would delete: 31 days, but the newest `keep` of each backup stay."""
    files = [{'path': p, 'mtime': os.stat(p).st_mtime} for p in now_files]
    old = [f for f in files if f['mtime'] < time.time() - 31 * 86400]
    release = bn.superseded_legacy([f['path'] for f in files], keep)
    return {os.path.basename(f['path']) for f in backup.backup_prune_candidates(old, files, keep, release)}


def _day(age):
    return time.strftime('%Y-%m-%d', time.localtime(time.time() - age * 86400))


def _legacy(tmp_path, ages, where='auth/backup_auth_appdata_%s.tar.gz'):
    return [touch(tmp_path / (where % _day(a)), a) for a in ages]


def _new(tmp_path, ages, where='core/appdata/core_appdata_auth_%s_020000.tar.gz'):
    return [touch(tmp_path / (where % _day(a)), a) for a in ages]


def test_old_name_ages_out_once_the_new_name_has_enough(tmp_path):
    legacy = _legacy(tmp_path, [29, 36, 43, 50])
    gone = _prune(tmp_path, legacy + _new(tmp_path, [1, 8, 15, 22]))
    assert gone == {os.path.basename(p) for p in legacy[1:]}              # past 31 days: gone; the younger one stays
    # without the release rule the old name keeps its last four copies for good
    files = [{'path': p, 'mtime': os.stat(p).st_mtime} for p in legacy]
    assert backup.backup_prune_candidates(files, files, 4) == []


def test_old_name_stays_until_the_new_name_has_enough(tmp_path):
    assert _prune(tmp_path, _legacy(tmp_path, [40, 47, 54, 61]) + _new(tmp_path, [1, 8, 15])) == set()


def test_removed_app_keeps_its_last_copies(tmp_path):
    icarus = touch(tmp_path / 'amp.example.lan' / 'backup_amp_Icarus01_config_2026-11-01.tar.gz', 56)
    other = _new(tmp_path, [1, 8, 15, 22], 'amp/game/amp_game_Valtry01_%s_010000.tar.gz')
    assert _prune(tmp_path, [icarus] + other) == set()
    assert _prune(tmp_path, _legacy(tmp_path, [100, 107, 114, 121, 128]) + other) == {
        'backup_auth_appdata_%s.tar.gz' % _day(128)}                      # today's rule: the newest four stay


@pytest.mark.parametrize('legacy,new', [
    ('databases/backup_dev_ledgr_%s.sql.gz', 'core/database/core_database_postgres.dev_ledgr_%s_020000.sql.gz'),
    ('databases/grants_%s.sql.gz', 'core/dbroles/core_dbroles_mariadb_%s_020000.sql.gz'),
    ('nas.example.lan/backup_nas.example.lan_config_%s.tar.gz', 'nas/config/nas_config_unraid_os_%s_020000.tar.gz'),
    ('nas.example.lan/backup_nas.example.lan_appdata_%s.tar.gz', 'nas/appdata/nas_appdata_docker_run_%s_020000.tar.gz'),
    ('auth/backup_auth_%s.versions.txt', 'core/images/core_images_auth_%s_020000.txt'),
])
def test_every_kind_finds_its_successor(tmp_path, legacy, new):
    old = _legacy(tmp_path, [40, 47], legacy)
    assert len(_prune(tmp_path, old + _new(tmp_path, [1, 8, 15, 22], new))) == 2


@pytest.mark.parametrize('new', [
    'nas2/config/nas2_config_unraid_os_%s_020000.tar.gz',                 # another host
    'nas/appdata/nas_appdata_docker_run_%s_020000.tar.gz',                # another kind
])
def test_another_backup_is_no_successor(tmp_path, new):
    old = _legacy(tmp_path, [40, 47], 'nas.example.lan/backup_nas.example.lan_config_%s.tar.gz')
    assert _prune(tmp_path, old + _new(tmp_path, [1, 8, 15, 22], new)) == set()

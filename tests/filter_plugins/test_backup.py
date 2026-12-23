"""filter_plugins/backup.py: direct unit tests. (db_archive_map and its parity test against the old Jinja went with
the copied discovery blocks it served: plan PR 2 replaced them with tasks/restore/discover_archives.yaml, whose
choice is archive_pick, tested here and end to end in tests/test_discover_archives.py.)"""

import backup
import pytest


def _found(name, *files):
    """One looped ansible.builtin.find result: item + files [{path, mtime}]."""
    return {'item': name, 'files': [{'path': p, 'mtime': m} for p, m in files], 'matched': len(files)}


def test_archive_pick_newest_by_mtime():
    res = [_found('auth', ('/b/auth/backup_auth_appdata_2026-12-01.tar.gz', 100),
                  ('/b/auth/backup_auth_appdata_2026-12-08.tar.gz', 300),
                  ('/b/auth/backup_auth_appdata_2026-11-24.tar.gz', 200))]
    out = backup.archive_pick(res)
    assert out == {'picked': {'auth': '/b/auth/backup_auth_appdata_2026-12-08.tar.gz'}, 'missing': [], 'allowed': []}


def test_archive_pick_same_mtime_is_stable():
    res = [_found('a', ('/x/b.tar.gz', 5), ('/x/a.tar.gz', 5))]
    assert backup.archive_pick(res)['picked'] == {'a': '/x/b.tar.gz'}


@pytest.mark.parametrize('allow', ['vpn', ['vpn'], ' vpn , other '])
def test_archive_pick_missing_and_allowed(allow):
    res = [_found('auth', ('/b/auth/a.tar.gz', 1)), _found('vpn'), _found('media'), {'item': 'dev', 'skipped': True}]
    out = backup.archive_pick(res, allow)
    assert out['picked'] == {'auth': '/b/auth/a.tar.gz'}
    assert out['missing'] == ['media', 'dev']            # loop order; a skipped item counts as missing
    assert out['allowed'] == ['vpn']


def test_archive_pick_empty():
    assert backup.archive_pick([]) == {'picked': {}, 'missing': [], 'allowed': []}
    assert backup.archive_pick(None, '') == {'picked': {}, 'missing': [], 'allowed': []}


@pytest.mark.parametrize('a,b,same', [
    ('/b/auth/backup_auth_appdata_2026-12-01.tar.gz', '/b/auth/backup_auth_appdata_2026-11-24.tar.gz', True),
    ('/b/h/backup_h_appdata_2026-12-01.tar.gz', '/b/h/backup_h_config_2026-12-01.tar.gz', False),
    ('/b/databases/backup_ledgr_2026-12-01.sql.gz', '/b/databases/backup_ledgrdemo_2026-12-01.sql.gz', False),
    ('/b/databases/grants_2026-12-01.sql.gz', '/b/databases/grants_2026-11-01.sql.gz', True),
    ('/b/u/autobackup_9.0.114_20261201_0300_1733000000000.unf',
     '/b/u/autobackup_9.0.114_20261124_0300_1732400000000.unf', True),
    ('/b/x/backup_a_2026-12-01.tar.gz', '/b/y/backup_a_2026-12-01.tar.gz', False),       # other directory
])
def test_backup_retention_group(a, b, same):
    assert (backup.backup_retention_group(a) == backup.backup_retention_group(b)) is same


def test_backup_prune_candidates_keeps_newest_per_group():
    def f(path, mtime):
        return {'path': path, 'mtime': mtime}
    active = [f('/b/s/backup_s_2026-12-%02d.tar.gz' % d, d) for d in range(1, 9)]       # mtime = day
    stopped = [f('/b/old/backup_old_2026-01-%02d.tar.gz' % d, -100 + d) for d in range(1, 7)]
    old = [x for x in active if x['mtime'] <= 4] + stopped                                 # past the age limit
    prune = backup.backup_prune_candidates(old, active + stopped, 4)
    assert [x['path'] for x in prune] == [x['path'] for x in active if x['mtime'] <= 4] + [
        '/b/old/backup_old_2026-01-01.tar.gz', '/b/old/backup_old_2026-01-02.tar.gz']
    assert backup.backup_prune_candidates(old, active + stopped, 0) == old
    assert backup.backup_prune_candidates([], active, 4) == []


GIB = 1024 ** 3


def test_share_floor_violations_inherits_default_and_reports_each_breach():
    floors = {'default': {'min_entries': 1, 'min_gib': 0}, 'Backup': {'min_gib': 60}, 'Photos': {'min_entries': 0}}
    stats = {'Backup': {'bytes': 10 * GIB, 'entries': 300}, 'Data': {'bytes': 5, 'entries': 0},
             'Photos': {'bytes': 0, 'entries': 0}}
    assert backup.share_floor_violations(stats, floors) == ['Backup: 10.0 GiB (< 60 GiB)', 'Data: 0 entries (< 1)']


def test_share_floor_violations_ok_skip_and_unmeasured():
    floors = {'default': {'min_entries': 1}, 'Backup': {'min_gib': 60}}
    assert backup.share_floor_violations({'Backup': {'bytes': 70 * GIB, 'entries': 5}}, floors) == []
    assert backup.share_floor_violations({'Backup': {'bytes': 1, 'entries': 5}}, floors, 'Backup, Data') == []
    assert backup.share_floor_violations({'Data': {}}, floors) == ['Data: not measured']
    assert backup.share_floor_violations({'Data': {'bytes': 1, 'entries': 1}}, None) == []

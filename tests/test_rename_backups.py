"""scripts/rename_backups.py (one-time move to the names of filter_plugins/backup_names.py) and
scripts/check_backup_names.py (nothing builds a name by hand). Delete the rename half with its script."""
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'filter_plugins')]
import check_backup_names as chk  # noqa: E402
import rename_backups as rb  # noqa: E402
from backup_names import backup_parse  # noqa: E402

MTIME = '1798358400.5'          # 2026-12-27 08:00 UTC


@pytest.fixture(autouse=True)
def chicago(monkeypatch):
    monkeypatch.setenv('TZ', 'America/Chicago')
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture(scope='module')
def facts():
    return rb.Facts(ROOT, {'postgres-immich': 'redemption'})


@pytest.mark.parametrize('old,new', [
    ('auth/backup_auth_appdata_2026-12-27.tar.gz', 'core/appdata/core_appdata_auth_2026-12-27_020000.tar.gz'),
    ('auth/backup_auth_2026-12-27.versions.txt', 'core/images/core_images_auth_2026-12-27_020000.txt'),
    ('databases/backup_dev_ledgr_2026-12-27.sql.gz', 'core/database/core_database_postgres.dev_ledgr_2026-12-27_020000.sql.gz'),
    ('databases/backup_databases_appdata_2026-12-27.tar.gz', 'core/appdata/core_appdata_databases_2026-12-27_020000.tar.gz'),
    ('databases/backup_immich_2026-12-27.sql.gz',
     'redemption/database/redemption_database_postgres-immich.immich_2026-12-27_020000.sql.gz'),
    ('databases/grants_2026-12-27.sql.gz', 'core/dbroles/core_dbroles_mariadb_2026-12-27_020000.sql.gz'),
    ('databases/pg_roles_postgres-immich_2026-12-27.sql.gz',
     'redemption/dbroles/redemption_dbroles_postgres-immich_2026-12-27_020000.sql.gz'),
    ('redemption.x.lan/backup_redemption.x.lan_appdata_2026-12-27.tar.gz',
     'redemption/appdata/redemption_appdata_docker_run_2026-12-27_020000.tar.gz'),
    ('redemption.x.lan/backup_redemption.x.lan_config_2026-12-27.tar.gz',
     'redemption/config/redemption_config_unraid_os_2026-12-27_020000.tar.gz'),
    ('amp.x.lan/backup_amp_My_Game01_config_2026-12-27.tar.gz', 'amp/game/amp_game_My_Game01_2026-12-27_020000.tar.gz'),
    ('amp.x.lan/amp_instances_2026-12-27.json', 'amp/inventory/amp_inventory_amp_registry_2026-12-27_020000.json'),
    # file time more than a day off its name (copied later): the name wins
    ('auth/backup_auth_appdata_2026-12-01.tar.gz', 'core/appdata/core_appdata_auth_2026-12-01_000000.tar.gz'),
])
def test_old_names_get_their_place(facts, old, new):
    assert rb.new_name(old, MTIME, facts) == (new, '')
    assert backup_parse(new), 'the filters read what the script writes'


def test_plan_reports_what_it_cannot_place(facts):
    lines = ['%s\t%s' % (MTIME, p) for p in (
        'databases/backup_nosuchdb_2026-12-27.sql.gz', 'notes.txt', 'nohost.x.lan/backup_nohost.x.lan_config_2026-12-27.tar.gz',
        'core/appdata/core_appdata_auth_2026-12-27_020000.tar.gz', 'auth/backup_auth_appdata_2026-12-27.tar.gz')]
    moves, problems, ignored = rb.plan(lines, facts, backup_parse)
    assert moves == [] and ignored == ['notes.txt']
    assert len(problems) == 3, problems                    # unknown database, unknown host, name already taken
    assert any('is already the name of' in p for p in problems)


MOVES = [('auth/old1', 'core/appdata/new1'), ('auth/old2', 'core/appdata/new2')]


def _files(base):
    return {str(p.relative_to(base)): p.read_text() for p in base.rglob('*') if p.is_file()}


def _base(tmp_path, *names):
    (tmp_path / 'auth').mkdir(mode=0o770)
    for n in names:
        (tmp_path / 'auth' / n).write_text(n)
    return tmp_path


def test_apply_previews_then_renames_and_undoes(tmp_path):
    base = _base(tmp_path, 'old1', 'old2')
    os.chmod(base / 'auth', 0o770)
    before = _files(base)
    assert rb.apply(str(base), MOVES) == (MOVES, [])
    assert _files(base) == before and not (base / 'core').exists(), 'a preview touches nothing'
    rb.apply(str(base), MOVES, yes=True)
    assert _files(base) == {'core/appdata/new1': 'old1', 'core/appdata/new2': 'old2'}
    assert not (base / 'auth').exists()
    assert (base / 'core' / 'appdata').stat().st_mode & 0o777 == 0o770
    rb.apply(str(base), MOVES, undo=True, yes=True)
    assert _files(base) == before


def test_apply_checks_everything_before_the_first_rename(tmp_path):
    base = _base(tmp_path, 'old1', 'old2')
    (base / 'core' / 'appdata').mkdir(parents=True)
    (base / 'core' / 'appdata' / 'new2').write_text('already here')
    before = _files(base)
    with pytest.raises(SystemExit):
        rb.apply(str(base), MOVES, yes=True)
    with pytest.raises(SystemExit):
        rb.apply(str(base), [('auth/old1', '../out')], yes=True)
    assert _files(base) == before


def test_apply_missing_files(tmp_path):
    base = _base(tmp_path, 'old1', 'other')
    with pytest.raises(SystemExit):
        rb.apply(str(base), MOVES, yes=True)
    rb.apply(str(base), MOVES, yes=True, allow_missing=True)
    assert _files(base) == {'core/appdata/new1': 'old1', 'auth/other': 'other'}, 'a folder still in use stays'


# ── scripts/check_backup_names.py ──────────────────────────────────────────────────────────────────────────────────

O2, C2 = '{' + '{', '}' + '}'


@pytest.mark.parametrize('line,count', [
    ('dest: "%s backup_base_dir %s/databases/x.sql"' % (O2, C2), 1),
    ('dest: "%s backup_base_dir ~ \'/databases\' %s"' % (O2, C2), 1),
    ('_file: "backup_%s item %s.tar.gz"' % (O2, C2), 1),
    ("patterns: ['backup_' ~ item ~ '_*']", 1),
    ('shell: ls grants_* | head -1', 1),
    ('dest: "%s backup_base_dir | backup_path(_file) %s"' % (O2, C2), 0),
    ('path: "%s backup_base_dir %s/tmp/verify_staging_x"' % (O2, C2), 0),
    ('path: "%s backup_base_dir %s"' % (O2, C2), 0),
    ('# was backup_%s item %s' % (O2, C2), 0),
])
def test_names_written_by_hand_are_found(line, count):
    assert len(chk.problems(line)) == count, chk.problems(line)


def test_the_repo_passes():
    assert chk.main() == 0

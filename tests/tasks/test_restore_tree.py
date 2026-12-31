"""files/backup/restore_tree.sh and its task: folders from an archive replace the live ones, and can be put back.

The script runs for real, on folders under tmp_path. Its paths are absolute in the archive too, so the archives are made
from the same tmp_path.
"""
import re
import subprocess
import tarfile
from pathlib import Path

import pytest

from test_backup_restore_tasks import Env, PLAYBOOK_BIN, debug, include  # noqa: F401

SCRIPT = Path(__file__).resolve().parents[2] / 'files' / 'backup' / 'restore_tree.sh'


def script(*args):
    p = subprocess.run(['bash', str(SCRIPT), *map(str, args)], capture_output=True, text=True, timeout=60, check=False)
    return p.returncode, p.stdout + p.stderr


def fill(folder, **files):
    folder.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        path = folder / name.replace('__', '/')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def content(folder):
    return {str(p.relative_to(folder)): p.read_text() for p in sorted(folder.rglob('*')) if p.is_file()}


@pytest.fixture
def apps(tmp_path):
    """Two apps with an archive of how they were; since then both changed, and web got a file the backup lacks."""
    base = tmp_path / 'opt'
    fill(base / 'web', conf='old', data__a='old a')
    fill(base / 'db', conf='old db')
    archive = tmp_path / 'archive.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        for name in ('web', 'db'):
            tar.add(base / name, arcname=str(base / name).lstrip('/'))
    fill(base / 'web', conf='new', data__a='new a', cache__x='1', cache__y='2')
    fill(base / 'db', conf='new db')
    return base, archive


OLD, NEW = {'conf': 'old', 'data/a': 'old a'}, {'conf': 'new', 'data/a': 'new a', 'cache/x': '1', 'cache/y': '2'}


def leftovers(base):
    return [p.name for p in base.iterdir() if p.name.startswith('.restore-')]


def test_restore_then_undo_then_nothing_is_left(apps):
    base, archive = apps
    rc, out = script('restore', 'r1', archive, base / 'web', base / 'db')
    assert rc == 0, out
    assert content(base / 'web') == OLD and content(base / 'db') == {'conf': 'old db'}
    assert re.findall(r'only in the previous data: (.*)', out) == ['%s/web/cache' % base], out     # not x and y as well
    assert (base / '.restore-r1').stat().st_mode & 0o777 == 0o700
    rc, out = script('undo', 'r1', base / 'web', base / 'db')
    assert rc == 0 and content(base / 'web') == NEW and content(base / 'db') == {'conf': 'new db'}, out
    assert leftovers(base) == []
    rc, out = script('undo', 'r1', base / 'web', base / 'db')                                      # once more
    assert rc == 0 and content(base / 'web') == NEW, out


def test_finish_deletes_only_the_previous_data(apps):
    base, archive = apps
    assert script('restore', 'r1', archive, base / 'web')[0] == 0
    assert script('finish', 'r1', base / 'web')[0] == 0
    assert content(base / 'web') == OLD and content(base / 'db') == {'conf': 'new db'} and leftovers(base) == []
    assert script('undo', 'r1', base / 'web')[0] == 0 and content(base / 'web') == OLD              # too late: no harm


def test_undo_of_another_restore_changes_nothing(apps):
    base, archive = apps
    assert script('restore', 'r1', archive, base / 'web')[0] == 0
    assert script('undo', 'r2', base / 'web')[0] == 0
    assert content(base / 'web') == OLD and leftovers(base) == ['.restore-r1']


def test_a_folder_that_was_not_there_goes_away_again(apps):
    base, archive = apps
    subprocess.run(['rm', '-r', str(base / 'web')], check=True)
    assert script('restore', 'r1', archive, base / 'web')[0] == 0 and content(base / 'web') == OLD
    assert script('undo', 'r1', base / 'web')[0] == 0 and not (base / 'web').exists()


def test_a_path_that_is_not_in_the_archive_changes_nothing(apps):
    base, archive = apps
    fill(base / 'other', conf='mine')
    rc, out = script('restore', 'r1', archive, base / 'web', base / 'other')
    assert rc == 1 and 'putting the previous data back' in out, out
    assert content(base / 'web') == NEW and content(base / 'other') == {'conf': 'mine'} and leftovers(base) == []


def test_a_cut_archive_changes_nothing(apps):
    base, archive = apps
    archive.write_bytes(archive.read_bytes()[:-40])
    rc, out = script('restore', 'r1', archive, base / 'web')
    assert rc == 1 and content(base / 'web') == NEW and leftovers(base) == [], out


def test_a_failure_in_the_swap_puts_every_path_back(apps, tmp_path, monkeypatch):
    """The fourth mv fails: web is done, db is moved aside, its new data does not get into place."""
    base, archive = apps
    stub = tmp_path / 'bin'
    fill(stub, mv='#!/bin/bash\nn=$(cat %(c)s 2>/dev/null || echo 0); n=$((n + 1)); echo $n > %(c)s\n'
                  '[ $n -ne 4 ] || exit 1\nexec /bin/mv "$@"\n' % {'c': tmp_path / 'count'})
    (stub / 'mv').chmod(0o755)
    monkeypatch.setenv('PATH', '%s:/usr/bin:/bin' % stub)
    rc, out = script('restore', 'r1', archive, base / 'web', base / 'db')
    assert rc == 1, out
    assert content(base / 'web') == NEW and content(base / 'db') == {'conf': 'new db'} and leftovers(base) == [], out


def test_a_failure_in_the_tidying_does_not_fail_the_restore(apps, tmp_path, monkeypatch):
    """The data is in place by then. A failure would be reported as "put back", which it is not."""
    base, archive = apps
    stub = tmp_path / 'bin'
    fill(stub, rm='#!/bin/bash\nexit 1\n')
    (stub / 'rm').chmod(0o755)
    monkeypatch.setenv('PATH', '%s:/usr/bin:/bin' % stub)
    rc, out = script('restore', 'r1', archive, base / 'web')
    assert rc == 0 and content(base / 'web') == OLD, out


def test_a_path_inside_another_comes_with_it(apps):
    base, archive = apps
    rc, out = script('restore', 'r1', archive, base / 'web' / 'data', '%s/' % (base / 'web'))
    assert rc == 0 and content(base / 'web') == OLD and out.count('restored: ') == 1, out


@pytest.mark.parametrize('path', ['/', '/opt', '/opt/', '/mnt/user/appdata', 'opt/web', '/opt/../etc/x', '/opt//web', ''])
def test_a_path_that_is_too_much_is_refused(apps, path):
    rc, out = script('restore', 'r1', apps[1], path)
    assert rc == 1 and ('too much to replace' in out or 'not an absolute path' in out), out


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
def test_the_task(apps, tmp_path):
    base, archive = apps
    env = Env(tmp_path)
    (env.dir / 'files').symlink_to(SCRIPT.parents[1])

    def step(action):
        return include('tasks/restore/restore_tree.yaml', _tree_action=action, _tree_paths=[str(base / 'web')],
                       _tree_archive=str(archive))
    look = {'ansible.builtin.command': 'cat %s' % (base / 'web' / 'conf'), 'register': 'now_is'}
    rc, out = env.run([step('restore'), look, debug('LEFT={{ _tree_left | join(",") }} CONF={{ now_is.stdout }}'),
                       step('undo'), look, debug('AFTER={{ now_is.stdout }}')], env={'TAR_PASSTHROUGH': '1'})
    assert rc == 0, out
    assert 'LEFT=%s/web/cache CONF=old' % base in out and 'AFTER=new' in out and leftovers(base) == [], out

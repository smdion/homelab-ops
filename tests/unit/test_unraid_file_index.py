"""files/backup/unraid_file_index.sh: a list of every file on an unRAID server, once a month (found 2026-12-30: the monthly
schedule never made one, because nothing passed the setting that turned it on)."""
import gzip
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _run(tmp_path, stamp):
    index = tmp_path / 'user/Backup/tower/inventory' / f'tower_inventory_file_index_{stamp}.txt.gz'
    done = subprocess.run(['bash', str(ROOT / 'files/backup/unraid_file_index.sh'), str(index)], text=True,
                          capture_output=True, env={**os.environ, 'UNRAID_SHARES': str(tmp_path / 'user')})
    return index, done


def _shares(tmp_path):
    (tmp_path / 'user/Movies/A film (2020)').mkdir(parents=True)
    (tmp_path / 'user/Movies/A film (2020)/film.mkv').write_text('x')
    (tmp_path / 'user/Backup').mkdir()


def test_it_lists_every_file_once_a_month(tmp_path):
    _shares(tmp_path)
    index, done = _run(tmp_path, '2027-01-03_230000')
    assert done.returncode == 0 and 'files listed' in done.stdout, done.stderr
    assert str(tmp_path / 'user/Movies/A film (2020)/film.mkv') in gzip.open(index, 'rt').read().splitlines()
    assert index.stat().st_mode & 0o077 == 0
    again, done = _run(tmp_path, '2027-01-10_230000')
    assert done.returncode == 0 and done.stdout.strip() == 'this month has a list' and not again.exists()


def test_it_keeps_three_lists_and_leaves_other_files_alone(tmp_path):
    _shares(tmp_path)
    other = tmp_path / 'user/Backup/tower/inventory/tower_inventory_other_2020-01-01_000000.json'
    for month in ('01', '02', '03', '04', '05'):
        index, done = _run(tmp_path, f'2027-{month}-07_230000')
        assert done.returncode == 0, done.stderr
        other.write_text('{}')
    assert sorted(p.name.split('_')[4] for p in index.parent.glob('*file_index*')) == ['2027-03-07', '2027-04-07', '2027-05-07']
    assert other.exists()


def test_no_shares_is_a_failure_and_leaves_nothing_half_done(tmp_path):
    (tmp_path / 'user').mkdir()
    index, done = _run(tmp_path, '2027-01-03_230000')
    # the folder of the list itself is under the shares: point the script at an empty tree instead
    empty = tmp_path / 'none'
    empty.mkdir()
    index.unlink(missing_ok=True)
    done = subprocess.run(['bash', str(ROOT / 'files/backup/unraid_file_index.sh'), str(index)], text=True,
                          capture_output=True, env={**os.environ, 'UNRAID_SHARES': str(empty)})
    assert done.returncode == 1 and 'no file found' in done.stderr
    assert list(index.parent.iterdir()) == []

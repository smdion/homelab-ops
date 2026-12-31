"""The copy check of backup_offline.yaml (files/backup/compare_copy.py) and what verify_offsite.yaml reads from B2.

rsync compares size and date, so a file that went bad after it was copied keeps looking fine. The check reads a part of
the offline copy back every week. B2 is the last resort and every download costs money, so there only the structure is
checked by default (roadmap G17).
"""

import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import PLAYBOOK_BIN, Env, debug, playbook_task

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tests' / 'filter_plugins'))
from conftest import render  # noqa: E402

_spec = importlib.util.spec_from_file_location('compare_copy', ROOT / 'files' / 'backup' / 'compare_copy.py')
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)

needs_ansible = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
LATER = 3600   # `since` in the future: every file counts as older than the sync


@pytest.fixture
def pair(tmp_path):
    """The same ten files on both sides, plus one in an excluded folder that only the source has."""
    source, copy = tmp_path / 'user', tmp_path / 'nas'
    for base in (source, copy):
        (base / 'Data' / 'sub').mkdir(parents=True)
        for i in range(10):
            (base / 'Data' / ('sub' if i % 2 else '.') / ('f%d' % i)).write_text('content %d' % i)
    (source / 'Data' / 'tmp').mkdir()
    (source / 'Data' / 'tmp' / 'staging').write_text('never copied')
    return source, copy


def run(pair, **kw):
    args = dict({'shares': ['Data'], 'exclude': ['Data/tmp'], 'part': 0, 'parts': 1,
                 'since': time.time() + LATER, 'seconds': 60}, **kw)
    return cc.compare(str(pair[0]), str(pair[1]), **args)


def test_equal_copies(pair):
    out = run(pair)
    assert (out['files'], out['problem_count'], out['skipped'], out['complete']) == (10, 0, 0, True)
    assert out['bytes'] == 10 * len('content 0')


def test_a_flipped_byte_with_the_same_size_and_date_is_found(pair):
    bad = pair[1] / 'Data' / 'sub' / 'f3'
    before = bad.stat()
    bad.write_text('content X')
    os.utime(bad, ns=(before.st_atime_ns, before.st_mtime_ns))
    (pair[1] / 'Data' / 'f4').unlink()
    out = run(pair)
    assert sorted(out['problems']) == ['Data/f4: missing', 'Data/sub/f3: differs']
    assert (out['files'], out['problem_count']) == (10, 2)


def test_the_parts_cover_every_file_once(pair):
    assert sum(run(pair, part=p, parts=4)['files'] for p in range(4)) == 10


def test_a_file_changed_after_the_sync_started_is_skipped(pair):
    (pair[0] / 'Data' / 'f0').write_text('new content')
    out = run(pair, since=0)
    assert (out['files'], out['problem_count'], out['skipped']) == (0, 0, 10)


def test_the_time_limit_ends_the_check_and_says_so(pair):
    out = run(pair, seconds=0)
    assert (out['files'], out['complete'], out['problem_count']) == (0, False, 0)


def test_a_share_that_is_a_link_is_followed_and_links_inside_are_not(pair):
    (pair[0] / 'Photos').symlink_to(pair[0] / 'Data')
    (pair[1] / 'Photos').symlink_to(pair[1] / 'Data')
    (pair[0] / 'Data' / 'link').symlink_to('nowhere')
    assert run(pair, shares=['Photos'], exclude=['Photos/tmp'])['files'] == 10


def test_a_share_that_cannot_be_listed_breaks_the_check(pair):
    with pytest.raises(OSError):
        run(pair, shares=['Gone'])


@needs_ansible
@pytest.mark.parametrize('case, ok, detail', [
    ('equal', 'True', '10 files read back and equal, 0.0 GiB'),
    ('bad', 'False', '1 of 10 files bad: Data/f2: differs'),
    ('broken', 'False', 'the check broke: '),
])
def test_the_playbook_tasks(tmp_path, pair, case, ok, detail):
    env = Env(tmp_path)
    (env.dir / 'files').symlink_to(ROOT / 'files')
    if case == 'bad':
        (pair[1] / 'Data' / 'f2').write_text('rotten')
    results = [{'rc': 0, 'item': 'Data' if case != 'broken' else 'Gone'}, {'rc': 3, 'item': 'NotSynced'}]
    rc, out = env.run(
        [playbook_task('backup_offline.yaml', 'Read a part of the offline copy back and compare it with the source'),
         playbook_task('backup_offline.yaml', 'Judge the copy check'),
         debug('OK={{ _copy_check_ok }} DETAIL={{ _copy_check_detail }}')],
        play_vars={'_mount_point': str(pair[1]), '_sync_results': results, 'synology_check_parts': 1,
                   'synology_check_seconds': 60, '_sync_started': {'stdout': str(int(time.time()) + LATER)},
                   'backup_definitions': {'src_base_path': str(pair[0]) + '/', 'exclude': ['Data/tmp']}})
    assert rc == 0, out
    assert 'OK=%s DETAIL=%s' % (ok, detail) in out, out


def test_the_check_sits_between_the_sync_and_the_unmount():
    block = next(t for t in yaml.safe_load((ROOT / 'backup_offline.yaml').read_text())[0]['tasks'] if 'block' in t)
    names = [t['name'] for t in block['block']]
    check = names.index('Read a part of the offline copy back and compare it with the source')
    assert names.index('Note when the sync starts (the copy check skips files changed after this)') \
        < names.index('Rsync share to Synology') < check < names.index('Unmount NFS share')
    assert block['block'][check]['failed_when'] is False   # a bad copy still gets unmounted and the Synology shut down


@pytest.mark.parametrize('extra, flag', [({}, ''), ({'verify_offsite_subset': '1/100'}, '--read-data-subset=1/100')])
def test_b2_data_is_only_read_when_asked(extra, flag):
    play = yaml.safe_load((ROOT / 'verify_offsite.yaml').read_text())[1]
    subset = render(play['vars']['_subset'], extra)
    task = next(t for t in play['tasks'] if 'block' in t)['block'][0]
    command = task['ansible.builtin.command']
    assert render(command[command.index('{{ (\'--read'):], {'_subset': subset}).strip() == flag


def test_the_alert_shows_the_end_of_the_error():
    task = playbook_task('verify_offsite.yaml', 'Set verify failed flag')
    stderr = 'Unable to find image locally\n' + 'pulling layer\n' * 60 + 'Fatal: pack 1a2b is damaged'
    detail = render(task['ansible.builtin.set_fact']['_verify_detail'],
                    {'_capped': False, 'ansible_failed_task': {'name': 'Check'}, 'ansible_failed_result': {'msg': 'non-zero return code', 'stderr': stderr}})
    assert detail.startswith('non-zero return code | ') and detail.endswith('Fatal: pack 1a2b is damaged')
    assert len(detail) < 250   # what the restores row keeps


@needs_ansible
@pytest.mark.parametrize('stderr, capped', [
    ('Load(<data/1a2b>): Cannot download file, download bandwidth or transaction (Class B) cap exceeded.', True),
    ('s3 error: Transaction Cap Exceeded', True),
    ('Fatal: pack 1a2b is damaged', False),
    ('', False),
])
def test_the_owners_download_cap_is_no_failure(tmp_path, stderr, capped):
    task = playbook_task('verify_offsite.yaml', 'Set verify failed flag')
    rc, out = Env(tmp_path).run(
        [task, debug('F={{ _verify_failed }} C={{ _verify_capped }} D={{ _verify_detail }}')],
        {'ansible_failed_task': {'name': 'Check'},
         'ansible_failed_result': {'msg': 'non-zero return code', 'stderr': stderr}})
    assert rc == 0 and f'F={not capped} C={capped}' in out, out
    assert ('daily cap' in out) is capped


def test_a_check_stopped_at_the_cap_writes_no_result():
    for name in ('Log the offsite proof to the restores table', 'Log the offsite verify to the maintenance table'):
        assert playbook_task('verify_offsite.yaml', name)['when'] == 'not (_verify_capped | bool)'

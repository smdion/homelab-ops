"""The download helpers that had no tests (remediation #28): prune_batch_file, ffmpeg_strict, the two Semaphore trigger
messages and the episode matching of alton_brown_sync. The scripts run as they do live, as a process on real files;
ffmpeg and ffprobe are small stubs."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

FILES = Path(__file__).resolve().parents[2] / 'files'


def _run(script, *args, **kw):
    return subprocess.run([sys.executable, str(FILES / script), *map(str, args)], capture_output=True, text=True,
                          timeout=30, check=False, **kw)


# --- prune_batch_file ------------------------------------------------------------------------------------------------

def _prune(tmp_path, batch, archive=None, *args):
    b, a = tmp_path / 'batch.txt', tmp_path / 'archive.txt'
    b.write_text(batch)
    if archive is not None:
        a.write_text(archive)
    res = _run('metube/prune_batch_file.py', b, a, *args)
    assert res.returncode == 0, res.stderr
    assert not (tmp_path / 'batch.txt.tmp').exists()
    return b.read_text(), res.stdout.strip()


@pytest.mark.parametrize('archive_line,archived,other', [
    ('youtube dQw4w9WgXcQ', 'https://www.youtube.com/watch?v=dQw4w9WgXcQ', 'https://www.youtube.com/watch?v=aaaaaaaaaaa'),
    ('youtube dQw4w9WgXcQ', 'https://www.youtube.com/watch?list=x&v=dQw4w9WgXcQ', 'https://youtu.be/dQw4w9WgXcR'),
    ('youtube dQw4w9WgXcQ', 'https://youtu.be/dQw4w9WgXcQ', 'https://youtu.be/aaaaaaaaaaa'),
    ('youtube dQw4w9WgXcQ', 'https://www.youtube.com/shorts/dQw4w9WgXcQ', 'https://www.youtube.com/shorts/aaaaaaaaaaa'),
    ('twitchvod v2861387113', 'https://www.twitch.tv/videos/2861387113', 'https://www.twitch.tv/videos/2861387114'),
])
def test_prune_drops_only_what_is_archived(tmp_path, archive_line, archived, other):
    text, said = _prune(tmp_path, f'{archived}\n{other}\n', archive_line + '\n')
    assert text == other + '\n'
    assert said == 'pruned 1 archived + 0 over-cap + 0 blank; 2 -> 1'


def test_prune_keeps_urls_it_does_not_recognise(tmp_path):
    batch = 'https://www.youtube.com/@channel/videos\nhttps://example.org/clip\n'
    assert _prune(tmp_path, batch, 'youtube dQw4w9WgXcQ\n') == (batch, 'nothing to prune')


def test_prune_cap_keeps_the_newest(tmp_path):
    urls = [f'https://youtu.be/video{i:06d}' for i in range(5)]
    text, _ = _prune(tmp_path, '\n'.join(urls) + '\n', '', 2)
    assert text.split() == urls[-2:]


def test_prune_without_an_archive_or_batch_file(tmp_path):
    batch = 'https://youtu.be/dQw4w9WgXcQ\n'
    assert _prune(tmp_path, batch) == (batch, 'nothing to prune')
    assert _run('metube/prune_batch_file.py', tmp_path / 'none.txt', tmp_path / 'archive.txt').stdout.strip() == 'no batch file'
    assert not (tmp_path / 'none.txt').exists()


# --- ffmpeg_strict ---------------------------------------------------------------------------------------------------

def _strict(tmp_path, stub, name='ffmpeg'):
    """Deploy the wrapper as ffmpeg + ffprobe in its own directory, first on PATH, with a stub as the real binary."""
    wrap, real = tmp_path / 'wrap', tmp_path / 'real'
    for d in (wrap, real):
        d.mkdir()
    for tool in ('ffmpeg', 'ffprobe'):
        (wrap / tool).write_bytes((FILES / 'metube/ffmpeg_strict.py').read_bytes())
        (real / tool).write_text('#!/bin/sh\n' + stub)
        os.chmod(real / tool, 0o755)
    path = os.pathsep.join([str(wrap), str(real), os.environ['PATH']])
    return subprocess.run([sys.executable, str(wrap / name), '-i', 'in'], capture_output=True, text=True, timeout=30,
                          check=False, env=dict(os.environ, PATH=path))


@pytest.mark.parametrize('line', [
    '[hls @ 0x1] Segment 12 of playlist 0 failed too many times, skipping',
    '[hls @ 0x1] Failed to open an initialization section in playlist 0',
    '[hls @ 0x1] Failed to reload playlist 0',
    '[https @ 0x1] Stream ends prematurely at 100, should be 200',
])
def test_ffmpeg_strict_fails_when_ffmpeg_lost_data(tmp_path, line):
    res = _strict(tmp_path, f"echo '{line}' >&2\nexec sleep 20\n")
    assert res.returncode == 1                       # and at once: the stub would sleep past the timeout of a slow stop
    assert line in res.stderr and 'aborting, ffmpeg dropped data' in res.stderr


@pytest.mark.parametrize('code', [0, 3])
def test_ffmpeg_strict_passes_everything_else_through(tmp_path, code):
    res = _strict(tmp_path, f"echo 'frame=1' >&2\necho \"args $*\"\nexit {code}\n")
    assert (res.returncode, res.stdout, res.stderr) == (code, 'args -i in\n', 'frame=1\n')


def test_ffmpeg_strict_as_ffprobe_is_the_real_ffprobe(tmp_path):
    res = _strict(tmp_path, "echo 'Failed to reload playlist' >&2\nexit 0\n", 'ffprobe')
    assert (res.returncode, res.stderr) == (0, 'Failed to reload playlist\n')


# --- Semaphore trigger messages --------------------------------------------------------------------------------------

@pytest.mark.parametrize('manifest,message', [
    (None, 'post-download sweep'),
    ('', 'post-download sweep'),
    ('not json\n', 'post-download sweep'),
    ('{"title": "One \\"quoted\\"", "uploader": "Ann"}\n', 'One "quoted" (Ann)'),
    ('{"title": "Old", "uploader": "A"}\n\n{"title": "New", "uploader": "B"}\n', '2 videos, latest: New (B)'),
])
def test_sweep_message(tmp_path, manifest, message):
    path = tmp_path / 'manifest'
    if manifest is not None:
        path.write_text(manifest)
    res = _run('metube/build_sweep_message.py', path, 12, 1)
    assert json.loads(res.stdout) == {'template_id': 12, 'project_id': 1, 'message': message}


@pytest.mark.parametrize('args,message', [
    ([], 'metube capture'),
    (['It\'s "50%" $HOME', 'Ann & Bob'], 'It\'s "50%" $HOME (Ann & Bob)'),
])
def test_capture_message(args, message):
    res = _run('metube/build_capture_message.py', 12, 1, *args)
    assert json.loads(res.stdout) == {'template_id': 12, 'project_id': 1, 'message': message}


# --- alton_brown_sync: which episodes to fetch -----------------------------------------------------------------------

@pytest.fixture
def alton(tmp_path):
    """The module, loaded with its config path pointing at a test config (it reads the config at import)."""
    conf = tmp_path / 'sync.conf'
    conf.write_text('[config]\nsonarr_key = k\nseries_id = 7\nseries_folder = Show\nsource_url = https://yt/@x\n'
                    f'tv_root = {tmp_path}\n'
                    'manual_overrides = [{"season": 0, "episode": 3, "url": "https://yt/special"}]\n')
    source = (FILES / 'sonarr/alton_brown_sync.py').read_text()
    marker = 'Path("/mnt/user/appdata/scripts/alton_brown_sync.conf")'
    assert marker in source
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader('alton_under_test', loader=None))
    exec(compile(source.replace(marker, f'Path({str(conf)!r})'), 'alton_brown_sync.py', 'exec'), module.__dict__)
    return module


def _listing(monkeypatch, module, titles):
    out = json.dumps({'entries': [{'id': f'id{i}', 'title': t} for i, t in enumerate(titles)]})
    monkeypatch.setattr(module.subprocess, 'run',
                        lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout=out, stderr=''))


def test_alton_only_the_series_own_episodes_count(monkeypatch, alton):
    _listing(monkeypatch, alton, ['Alton Brown Cooks Food | Episode 16: Steak', 'QQ Episode 16: Questions',
                                  'alton brown cooks food|episode 4', 'Trailer'])
    assert [(v['episode'], v['url'][-3:]) for v in alton.list_channel_videos()] == [(16, 'id0'), (4, 'id2')]


def test_alton_needs_what_sonarr_knows_and_has_no_file_for(alton):
    episodes = [{'seasonNumber': 1, 'episodeNumber': 1, 'hasFile': True},
                {'seasonNumber': 1, 'episodeNumber': 2, 'hasFile': False},
                {'seasonNumber': 0, 'episodeNumber': 3, 'hasFile': False}]
    videos = [{'episode': n, 'url': f'https://yt/{n}'} for n in (1, 2, 9)]      # 9: not in Sonarr yet
    assert [n['url'] for n in alton.build_needed(episodes, videos)] == ['https://yt/2', 'https://yt/special']


def test_alton_file_names_have_no_path_characters(alton):
    assert alton.sanitize('Ham/Eggs: "why?"') == 'Ham-Eggs- -why--'

"""files/sonarr/alton_brown_sync.py: which episodes it fetches, where they go, and that every outcome that needs
someone is posted (nothing else watches the script). The metube container and Sonarr are stand-ins; the files are real."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _d in ('files/sonarr', 'files/pia', 'filter_plugins'):
    if str(ROOT / _d) not in sys.path:
        sys.path.insert(0, str(ROOT / _d))

import alton_brown_sync as sync  # noqa: E402

TITLES = ['Alton Brown Cooks Food | Episode 1: Eggs', 'Alton Brown Cooks Food | Episode 2: Ham/Rye',
          'QQ Episode 2: Questions', 'alton brown cooks food|episode 9', 'Trailer', None]


class World:
    """The metube container and Sonarr."""

    def __init__(self, tmp_path):
        self.staging, self.tv = tmp_path / 'staging', tmp_path / 'tv'
        self.staging.mkdir()
        self.tv.mkdir()
        self.config = tmp_path / 'config.json'
        self.config.write_text(json.dumps({
            'sonarr_url': 'http://sonarr', 'sonarr_key': 'k', 'series_id': 7, 'series_folder': 'Show',
            'source_url': 'https://yt/@x', 'tv_root': str(self.tv), 'staging_host_dir': str(self.staging),
            'staging_container_dir': '/in/container', 'cookies_path': '/cookies', 'discord': {'webhook_id': '1'},
            'manual_overrides': [{'season': 0, 'episode': 3, 'url': 'https://yt/special'}]}))
        self.episodes = [{'seasonNumber': 1, 'episodeNumber': 1, 'hasFile': True, 'title': 'Eggs'},
                         {'seasonNumber': 1, 'episodeNumber': 2, 'hasFile': False, 'title': 'Ham/Rye'},
                         {'seasonNumber': 0, 'episodeNumber': 3, 'hasFile': False, 'title': 'Special'}]
        self.broken = ()      # URLs yt-dlp fails on
        self.ran, self.commands, self.posts = [], [], []

    def docker(self, argv, **_):
        assert argv[:3] == ['docker', 'exec', 'metube']
        url = argv[-1]
        self.ran.append(url)
        if url in self.broken:
            return subprocess.CompletedProcess(argv, 1, stdout='', stderr='WARNING: x\nERROR: Sign in to confirm\n')
        if '--flat-playlist' in argv:
            out = json.dumps({'entries': [{'id': f'id{i}', 'title': t} for i, t in enumerate(TITLES)]})
        elif 'yt-dlp' in argv:
            name = url.rsplit('/', 1)[1].replace('watch?v=', '') + '.mp4'
            (self.staging / name).write_text(url)
            out = f'/in/container/{name}\n'
        else:
            out = ''
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr='')

    def sonarr(self, cfg, path, body=None):
        if body is None:
            assert path == 'episode?seriesId=7'
            return self.episodes
        self.commands.append(body)
        return {}

    def run(self, *args):
        return sync.main(['--config', str(self.config), *args])

    def library(self):
        return sorted(str(p.relative_to(self.tv)) for p in self.tv.rglob('*') if p.is_file())


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path)
    monkeypatch.setattr(sync.subprocess, 'run', w.docker)
    monkeypatch.setattr(sync, 'sonarr', w.sonarr)
    monkeypatch.setattr(sync.discord_post, 'post', lambda style, title, status, detail, fields, agent:
                        w.posts.append((status, detail, [(n, v) for n, v, _ in fields])))
    return w


EP2 = 'Show/Season 01/Show - S01E02 - Ham-Rye.mp4'
SPECIAL = 'Show/Season 00/Show - S00E03 - Special.mp4'


def test_it_adds_what_sonarr_knows_and_has_no_file_for(world):
    """Not episode 1 (has a file), not 9 (Sonarr does not know it), and episode 2 is the series' own, not QQ's."""
    assert world.run() == 0
    assert world.library() == [SPECIAL, EP2]
    assert (world.tv / EP2).read_text() == 'https://www.youtube.com/watch?v=id1'
    assert not list(world.staging.iterdir())
    assert world.commands == [{'name': 'RescanSeries', 'seriesId': 7}]
    assert world.posts == [('successful', 'added 2 episode(s) to Sonarr',
                            [('Added', '- S01E02 - Ham/Rye\n- S00E03 - Special')])]


def test_nothing_needed_is_quiet(world):
    for episode in world.episodes:
        episode['hasFile'] = True
    assert world.run() == 0
    assert world.ran == ['https://yt/@x'] and not world.commands and not world.posts


def test_a_dry_run_only_lists(world, capsys):
    assert world.run('--dry-run') == 0
    assert 'Would download S01E02 - Ham/Rye' in capsys.readouterr().out
    assert world.ran == ['https://yt/@x'] and not world.library() and not world.commands and not world.posts


def test_one_bad_video_does_not_stop_the_others_and_is_posted(world):
    world.broken = ('https://www.youtube.com/watch?v=id1',)
    assert world.run() == 1
    assert world.library() == [SPECIAL]
    assert world.commands
    assert [(status, fields) for status, _, fields in world.posts] == [
        ('successful', [('Added', '- S00E03 - Special')]),
        ('failed', [('S01E02 - Ham/Rye', 'yt-dlp failed (exit 1): ERROR: Sign in to confirm')])]


def test_a_run_that_cannot_list_the_channel_is_posted(world):
    world.broken = ('https://yt/@x',)
    assert world.run() == 1
    assert world.posts == [('failed', 'the run stopped before it was done',
                            [('Error', 'yt-dlp failed (exit 1): ERROR: Sign in to confirm')])]


def test_a_dry_run_that_fails_posts_nothing_but_fails(world):
    """The deploy ends with one: the deploy has to fail, and Semaphore reports that."""
    world.broken = ('https://yt/@x',)
    assert world.run('--dry-run') == 1
    assert not world.posts


def test_without_the_share_nothing_is_downloaded(world):
    world.tv.rmdir()
    assert world.run() == 1
    assert not world.ran and not world.tv.exists()
    assert 'is the share mounted?' in world.posts[0][2][0][1]

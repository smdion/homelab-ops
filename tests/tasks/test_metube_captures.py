"""tasks/media/metube_*.yaml: a finished video is read from the list yt-dlp wrote, a capture ends up on the list it reads.

The shell steps run here for real, with a `docker` that runs the command on this machine.
"""

import json
import os
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
STEPS = {t['name']: t for name in ('metube_sweep', 'metube_dispatch')
         for t in yaml.safe_load((ROOT / 'tasks' / 'media' / (name + '.yaml')).read_text())}


@pytest.fixture
def box(tmp_path):
    stub = tmp_path / 'bin' / 'docker'
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')   # docker exec <container> <command>
    stub.chmod(0o755)
    (tmp_path / 'captures').mkdir()
    (tmp_path / 'list').write_text('https://example.com/old\n')

    def run(step):
        command = jinja2.Template(STEPS[step]['ansible.builtin.shell']).render(
            metube_container='metube', metube_capture_dir=tmp_path / 'captures', ytdlp_batch_file=tmp_path / 'list',
            metube_manifest=tmp_path / 'manifest')
        path = '%s:%s' % (stub.parent, os.environ['PATH'])
        return subprocess.run(['sh', '-c', command], env={'PATH': path}, capture_output=True, text=True,
                              check=True).stdout.strip()

    run.dir = tmp_path
    return run


def _capture(box, name, url):
    (box.dir / 'captures' / name).write_text('[Desktop Entry]\nType=Link\nURL=%s\n' % url)


def test_a_capture_ends_up_on_the_list(box):
    _capture(box, 'A video.desktop', 'https://example.com/1')
    (box.dir / 'captures' / 'notes.txt').write_text('URL=https://example.com/no\n')
    assert len(box('Count the captures a dry run leaves waiting').splitlines()) == 1
    assert box('Process bookmarklet captures into batch file') == 'processed 1 url(s) from 1 capture(s)'
    assert (box.dir / 'list').read_text().split() == ['https://example.com/old', 'https://example.com/1']
    assert os.listdir(box.dir / 'captures') == ['notes.txt']


def test_a_title_that_starts_with_a_dot_is_not_skipped(box):
    """A video titled "." waited in the folder for a month: '*.desktop' leaves out names that start with a dot."""
    _capture(box, '..desktop', 'https://example.com/2')
    _capture(box, '.hack.desktop', 'https://example.com/3')
    assert len(box('Count the captures a dry run leaves waiting').splitlines()) == 2
    assert box('Process bookmarklet captures into batch file') == 'processed 2 url(s) from 2 capture(s)'
    assert sorted((box.dir / 'list').read_text().split()[1:]) == ['https://example.com/2', 'https://example.com/3']
    assert os.listdir(box.dir / 'captures') == []


def test_nothing_waiting_starts_nothing(box):
    assert box('Process bookmarklet captures into batch file') == 'no_captures'
    assert (box.dir / 'list').read_text() == 'https://example.com/old\n'


def test_the_finished_videos_are_read_and_a_broken_line_is_left_out(box):
    videos = [{'title': 'Launch 💜 "quoted" \\ $HOME'}, {'title': "it's"}]
    lines = [json.dumps(videos[0], ensure_ascii=False), '{broken}', '', 'text', json.dumps(videos[1])]
    (box.dir / 'manifest').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    assert json.loads(box('Parse downloaded video metadata')) == videos

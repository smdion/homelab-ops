"""tasks/media/metube_dispatch.yaml: every capture ends up on the yt-dlp list, whatever the video is called.

A video titled "." waited in the capture folder for a month: the step looked for '*.desktop', which leaves out names
that start with a dot. The two shell steps run here for real, with a `docker` that runs the command on this machine.
"""

import os
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
STEPS = {t['name']: t for t in yaml.safe_load((ROOT / 'tasks' / 'media' / 'metube_dispatch.yaml').read_text())}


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
            metube_container='metube', metube_capture_dir=tmp_path / 'captures', ytdlp_batch_file=tmp_path / 'list')
        path = '%s:%s' % (stub.parent, os.environ['PATH'])
        return subprocess.run(['sh', '-c', command], env={'PATH': path}, capture_output=True, text=True,
                              check=True).stdout.strip()

    run.dir = tmp_path
    return run


def _capture(box, name, url):
    (box.dir / 'captures' / name).write_text('[Desktop Entry]\nType=Link\nURL=%s\n' % url)


def test_a_title_that_starts_with_a_dot_is_downloaded_too(box):
    _capture(box, 'A video.desktop', 'https://example.com/1')
    _capture(box, '..desktop', 'https://example.com/2')
    _capture(box, '.hack.desktop', 'https://example.com/3')
    (box.dir / 'captures' / 'notes.txt').write_text('URL=https://example.com/no\n')
    assert box('Count the captures a dry run leaves waiting') == '3'
    assert box('Process bookmarklet captures into batch file') == 'processed 3 url(s) from 3 capture(s)'
    lines = (box.dir / 'list').read_text().split()
    assert lines[0] == 'https://example.com/old'
    assert sorted(lines[1:]) == ['https://example.com/%d' % n for n in (1, 2, 3)]
    assert os.listdir(box.dir / 'captures') == ['notes.txt']


def test_nothing_waiting_starts_nothing(box):
    assert box('Process bookmarklet captures into batch file') == 'no_captures'
    assert (box.dir / 'list').read_text() == 'https://example.com/old\n'

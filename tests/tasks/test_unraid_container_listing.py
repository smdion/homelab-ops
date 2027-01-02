"""The list of running containers on an unRAID server, for its backup and its update: a docker that does not answer fails
the run, and never reads as "nothing runs here"."""
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from conftest import render

ROOT = Path(__file__).resolve().parents[2]


def _find(tasks, name):
    for task in tasks:
        if task.get('name') == name:
            return task
        found = _find([t for key in ('block', 'rescue', 'always') for t in task.get(key) or []], name)
        if found:
            return found
    return None


@pytest.mark.parametrize('file, name, exclude', [
    ('tasks/docker/docker_stop.yaml', 'Get running Docker containers', '_docker_exclude_containers'),
    ('tasks/update/docker_run.yaml', 'Enumerate unRAID containers', 'update_exclude_containers'),
])
@pytest.mark.parametrize('docker, excluded, code, names', [
    ('printf "plex\\nSemaphore\\n"', ['semaphore'], 0, ['plex']),
    ('printf "plex\\n"', [], 0, ['plex']),
    ('echo semaphore', ['semaphore'], 0, []),
    ('true', ['semaphore'], 0, []),
    ('exit 1', ['semaphore'], 2, []),
    ('exit 1', [], 2, []),
])
def test_listing(tmp_path, file, name, exclude, docker, excluded, code, names):
    task = _find(yaml.safe_load((ROOT / file).read_text()), name)
    assert 'failed_when' not in task
    stub = tmp_path / 'docker'
    stub.write_text('#!/bin/sh\n%s\n' % docker)
    stub.chmod(0o755)
    run = subprocess.run(['/bin/sh', '-c', render(task['ansible.builtin.shell'], {exclude: excluded})],
                         capture_output=True, text=True, check=False, env={'PATH': '%s:%s' % (tmp_path, os.environ['PATH'])})
    assert (run.returncode, run.stdout.split()) == (code, names), run.stderr

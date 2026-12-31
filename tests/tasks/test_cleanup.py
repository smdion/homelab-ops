"""What the weekly clean-up (maintain_cleanup.yaml) removes on the game server host, and how it reads Docker's sizes."""

import os
import time

import pytest
from test_backup_restore_tasks import PLAYBOOK_BIN, Env, debug, include, playbook_task

pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
DAY = 86400


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def _file(path, days_old=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('x')
    os.utime(path, (time.time() - days_old * DAY,) * 2)


def test_amp_clean_up_removes_only_what_is_old_or_a_crash_dump(env, tmp_path):
    data = tmp_path / 'amp' / '.ampdata'
    for i, name in enumerate(('new', 'middle', 'old')):
        (data / 'Versions/Mainline' / name).mkdir(parents=True)
        os.utime(data / 'Versions/Mainline' / name, (time.time() - i * DAY,) * 2)
        _file(data / ('instances.json-%s.bak' % name), i)
    game = data / 'instances' / 'Game01'
    keep = [game / 'core-keeper.kvp', game / 'corelib.dll', game / 'core.json', game / 'AMP_Logs/today.log',
            data / 'instances.json']
    gone = [game / 'core', game / 'deep' / 'core.12345']
    for path in keep + gone:
        _file(path)
    # A world's database keeps its newest changes in a .log file: not a log, however old
    old_keep = [game / 'Saved/Worlds/ABC/089000.log', game / 'Saved/Backups/Worlds/ABC/088973.log']
    old_gone = [game / 'AMP_Logs/AMPLOG 1.log', game / 'game/Saved/Logs/R5.log', game / 'game/logs/backup/x.log.1']
    for path in old_keep + old_gone:
        _file(path, 40)
    keep += old_keep
    gone += old_gone
    tasks = [dict(playbook_task('tasks/host/amp_cleanup.yaml', n)) for n in ('Find what can go', 'Remove it')]
    code, out = env.run(tasks, {'amp_home': str(tmp_path / 'amp'), 'amp_versions_keep': 2})
    assert code == 0, out
    assert sorted(p.name for p in (data / 'Versions/Mainline').iterdir()) == ['middle', 'new']
    assert sorted(p.name for p in data.glob('*.bak')) == ['instances.json-middle.bak', 'instances.json-new.bak']
    assert [p.name for p in keep if not p.exists()] == []
    assert [p.name for p in gone if p.exists()] == []


DF = '''TYPE            TOTAL     ACTIVE    SIZE      RECLAIMABLE
Images          4         3         2.5GB     500MB (20%)
Containers      3         3         100MB     0B (0%)
Local Volumes   5         2         1.2GB     800MB (66%)
Build Cache     0         0         0B        0B
'''


@pytest.mark.parametrize('script,want', [("cat <<'E'\n%sE\n" % DF, [4.0, 2500.0, 5.0, 1200.0, 100.0]), ('exit 1\n', None)])
def test_docker_sizes(env, script, want):
    """The sizes for Grafana in MB; a Docker that does not answer fails the step instead of logging zeros."""
    (env.bin / 'docker').write_text('#!/bin/bash\n' + script)
    tasks = [playbook_task('tasks/docker/prune.yaml', n) for n in ('Capture Docker disk usage', 'Parse Docker disk usage metrics')]
    code, out = env.run([*tasks, debug('SIZES={{ _docker_sizes | to_json }}')])
    if want is None:
        assert code != 0 and 'SIZES=' not in out
    else:
        assert code == 0 and 'SIZES=%s' % want in out, out


def test_both_files_are_what_the_playbook_includes():
    assert playbook_task('maintain_cleanup.yaml', 'Prune and measure')['ansible.builtin.include_tasks'] == 'tasks/docker/prune.yaml'
    wanted = include('tasks/host/amp_cleanup.yaml')['ansible.builtin.include_tasks']
    assert playbook_task('maintain_cleanup.yaml', 'Remove old AMP files and unused images')['ansible.builtin.include_tasks'] == wanted

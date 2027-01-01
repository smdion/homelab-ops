"""roles/docker_stacks/tasks/guard_unmanaged_override.yaml (plan E-PR1, audit #82), run for real with ansible-playbook against a
fake stack dir (the harness of test_backup_restore_tasks.py: localhost, no real host or vault).

docker compose reads <stack dir>/docker-compose.override.yaml by default, so an override the repo does not render is
applied silently. The guard fails the deploy on one, moves it aside with -e remove_unmanaged_override=yes (or on a
restore), and never touches a managed override or anything in a stage-only run.
"""
from pathlib import Path

import pytest

from test_backup_restore_tasks import Env, PLAYBOOK_BIN  # noqa: F401  (PLAYBOOK_BIN drives the skip marker there)

pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

OVERRIDE = 'docker-compose.override.yaml'
GUARD = Path(__file__).resolve().parents[2] / 'roles' / 'docker_stacks' / 'tasks' / 'guard_unmanaged_override.yaml'


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def stack_dir(tmp_path, with_override):
    d = tmp_path / 'opt' / 'stacks' / 'vpn'
    d.mkdir(parents=True)
    (d / 'docker-compose.yaml').write_text('services: {}\n')
    if with_override:
        (d / OVERRIDE).write_text('networks:\n  default:\n    ipam: {}\n')
    return d


def guard(env, d, staged=False, stage_only=False, **include_vars):
    tasks = [
        {'name': 'guard', 'ansible.builtin.include_tasks': str(GUARD),
         'vars': dict({'_docker_stacks_dir': str(d), '_current_stack': 'vpn',
                       '_docker_stacks_override_staged': staged, 'docker_stacks_stage_only': stage_only},
                      **include_vars)},
        {'name': 'show', 'ansible.builtin.debug': {'msg': 'UNMANAGED={{ _docker_stacks_unmanaged }}'}},
    ]
    extra = {}
    if 'remove_unmanaged_override' in include_vars:
        extra['remove_unmanaged_override'] = include_vars.pop('remove_unmanaged_override')
        tasks[0]['vars'].pop('remove_unmanaged_override')
    return env.run(tasks, extra=extra)


def moved(d):
    return sorted(p.name for p in d.iterdir() if p.name.startswith(OVERRIDE + '.unmanaged-'))


def test_no_override_passes(env, tmp_path):
    d = stack_dir(tmp_path, with_override=False)
    rc, out = guard(env, d)
    assert rc == 0, out
    assert 'UNMANAGED=False' in out, out


def test_managed_override_is_left_alone(env, tmp_path):
    # code_server: stacks/code_server/docker-compose.override.j2 renders it, so the deploy stages it
    d = stack_dir(tmp_path, with_override=True)
    rc, out = guard(env, d, staged=True)
    assert rc == 0, out
    assert 'UNMANAGED=False' in out, out
    assert (d / OVERRIDE).exists() and moved(d) == []


def test_unmanaged_override_fails_and_stays(env, tmp_path):
    d = stack_dir(tmp_path, with_override=True)
    rc, out = guard(env, d)
    assert rc != 0, out
    assert 'docker compose would apply it silently' in out, out
    assert 'remove_unmanaged_override=yes' in out, out
    assert (d / OVERRIDE).exists() and moved(d) == []


def test_flag_moves_it_aside(env, tmp_path):
    d = stack_dir(tmp_path, with_override=True)
    rc, out = guard(env, d, remove_unmanaged_override='yes')
    assert rc == 0, out
    assert not (d / OVERRIDE).exists(), out
    assert len(moved(d)) == 1, list(d.iterdir())


def test_stage_only_never_moves(env, tmp_path):
    # a dry run, pull_only: with the flag it only reports; without it, it fails like a real deploy
    d = stack_dir(tmp_path, with_override=True)
    rc, out = guard(env, d, stage_only=True, remove_unmanaged_override='yes')
    assert rc == 0, out
    assert 'A real deploy would move the unmanaged override' in out, out
    assert (d / OVERRIDE).exists() and moved(d) == []
    rc, out = guard(env, d, stage_only=True)
    assert rc != 0, out
    assert (d / OVERRIDE).exists() and moved(d) == []


def test_restore_moves_it_with_a_warning(env, tmp_path):
    # backups include the stack dir: a restore brings an old hand-made override back; the repo wins
    d = stack_dir(tmp_path, with_override=True)
    rc, out = guard(env, d, _unmanaged_override_auto_move=True)
    assert rc == 0, out
    assert 'WARNING: the restored stack dir held an unmanaged' in out, out
    assert not (d / OVERRIDE).exists() and len(moved(d)) == 1

"""roles/docker_stacks/tasks/deploy_one.yaml: putting the validated files in place reports a change only when one of them
differs from the live file, because the alert of a deploy lists the steps that changed something. The real task is run."""

import subprocess
from pathlib import Path

import pytest
import yaml

from test_backup_restore_tasks import Env, debug, pytestmark  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def activate(tmp_path, files, override=False, stack_dir=None):
    tmp_path.mkdir(exist_ok=True)
    stack = stack_dir or tmp_path / 'stack'
    stack.mkdir(exist_ok=True)
    for name, text in files.items():
        (stack / name).write_text(text)
    task = next(t for t in yaml.safe_load((ROOT / 'roles/docker_stacks/tasks/deploy_one.yaml').read_text())
                if t.get('name', '').startswith('Activate validated config'))
    rc, out = Env(tmp_path).run(
        [task, debug('changed={{ _docker_stacks_activated.changed }} [{{ _docker_stacks_activated.stdout_lines | join(",") }}]')],
        {'_current_stack': 'infra', '_docker_stacks_dir': str(stack), '_docker_stacks_override_staged': override,
         'docker_stacks_stage_only': False})
    return rc, out, stack


@pytest.mark.parametrize('live,expected', [
    ({'.env': 'A=1', 'docker-compose.yaml': 'x'}, 'changed=False []'),
    ({'.env': 'A=0', 'docker-compose.yaml': 'x'}, 'changed=True [changed: .env]'),
    ({}, 'changed=True [changed: .env,changed: docker-compose.yaml]'),       # first deploy
])
def test_only_a_different_file_is_a_change(tmp_path, live, expected):
    rc, out, stack = activate(tmp_path / 'a', dict(live, **{'.env.new': 'A=1', 'docker-compose.yaml.new': 'x'}))
    assert rc == 0, out
    assert expected in out
    assert (stack / '.env').read_text() == 'A=1' and (stack / 'docker-compose.yaml').read_text() == 'x'
    assert not list(stack.glob('*.new')) and not (stack / '.env.new').exists()


def test_the_override_file_is_moved_only_when_it_was_staged(tmp_path):
    new = {'.env.new': 'A', 'docker-compose.yaml.new': 'x', 'docker-compose.override.yaml.new': 'o'}
    rc, out, stack = activate(tmp_path / 'a', new, override=True)
    assert rc == 0, out
    assert (stack / 'docker-compose.override.yaml').read_text() == 'o'
    rc, out, stack = activate(tmp_path / 'b', new)
    assert rc == 0, out
    assert not (stack / 'docker-compose.override.yaml').exists()


def test_a_missing_staged_file_fails_the_deploy(tmp_path):
    rc, out, _stack = activate(tmp_path / 'a', {'.env.new': 'A'})
    assert rc != 0, out


def test_the_script_is_valid_shell():
    text = (ROOT / 'roles/docker_stacks/tasks/deploy_one.yaml').read_text()
    script = next(t for t in yaml.safe_load(text)
                  if t.get('name', '').startswith('Activate validated config'))['ansible.builtin.shell']
    head = script.replace("{{ ' docker-compose.override.yaml' if _docker_stacks_override_staged | bool else '' }}", '')
    assert subprocess.run(['sh', '-n', '-c', head], check=False).returncode == 0

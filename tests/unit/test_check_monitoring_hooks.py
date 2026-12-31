"""scripts/check_monitoring_hooks.py: every playbook that touches a host ends with the shared monitoring play."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))

import check_monitoring_hooks as check  # noqa: E402

HOOKED = ('- name: Sync\n  ansible.builtin.import_playbook: _sync_monitoring.yaml\n'
          '  vars:\n    playbook_name: "deploy_x.yaml"\n')


@pytest.fixture
def repo(tmp_path):
    (tmp_path / 'tasks/vm').mkdir(parents=True)
    include = '- ansible.builtin.include_tasks: tasks/monitoring/monitoring_hook.yaml\n'
    (tmp_path / '_sync_monitoring.yaml').write_text(include)
    (tmp_path / 'tasks/vm/post_build.yaml').write_text(include)
    (tmp_path / 'deploy_x.yaml').write_text(HOOKED)
    return tmp_path


def test_the_repo_itself_is_fine():
    found, count = check.problems()
    assert found == [] and count > 12


def test_every_settings_only_playbook_exists():
    assert [n for n in check.CONFIG_ONLY if not (ROOT / f'{n}.yaml').exists()] == []


def test_a_settings_only_playbook_does_not_sync(repo):
    (repo / 'deploy_app_config.yaml').write_text('- hosts: all\n')
    assert check.problems(repo) == ([], 1)
    (repo / 'deploy_app_config.yaml').write_text(HOOKED)
    assert check.problems(repo)[0] == ['deploy_app_config.yaml is in CONFIG_ONLY but imports _sync_monitoring.yaml']


def test_hooked_directly_or_through_post_build(repo):
    (repo / 'build_y.yaml').write_text('- include_tasks: tasks/vm/post_build.yaml\n')
    assert check.problems(repo) == ([], 2)


def test_a_comment_is_not_a_hook(repo):
    (repo / 'deploy_x.yaml').write_text(
        '# see tasks/monitoring/monitoring_hook.yaml\n# import_playbook: _sync_monitoring.yaml\n- hosts: all\n')
    assert len(check.problems(repo)[0]) == 1


def test_a_copied_playbook_name(repo):
    (repo / 'deploy_z.yaml').write_text(HOOKED)
    assert check.problems(repo)[0] == ['deploy_z.yaml passes playbook_name deploy_x.yaml']


def test_the_shared_play_without_the_hook(repo):
    (repo / '_sync_monitoring.yaml').write_text('- hosts: localhost\n')
    assert check.problems(repo)[0] == ['_sync_monitoring.yaml does not include tasks/monitoring/monitoring_hook.yaml']

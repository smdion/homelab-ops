"""scripts/check_task_includes.py: role task paths (plan PR 9).

Fake paths are joined at run time: the checker flags any literal task-file path in the repo that does not exist.
"""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    'check_task_includes', Path(__file__).resolve().parent.parent / 'scripts' / 'check_task_includes.py')
cti = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cti)

T = 'tasks'
ROLE_FILE = '/'.join(('roles', 'base', T, 'x.yaml'))
FLAT_FILE = '/'.join((T, 'common', 'x.yaml'))


def test_a_role_path_is_a_role_ref_not_a_flat_tasks_ref():
    line = '# see ' + ROLE_FILE
    assert cti.ROLE_REF.findall(line) == [ROLE_FILE]
    assert cti.REF.findall(line) == []          # the tail of a role path is not a flat tasks/ ref


def test_a_flat_path_is_still_a_flat_ref():
    line = 'ansible.builtin.include_tasks: ' + FLAT_FILE
    assert cti.REF.findall(line) == [FLAT_FILE]
    assert cti.ROLE_REF.findall(line) == []


def test_role_task_files_are_recognised():
    m = cti.ROLE_TASKS.match(ROLE_FILE)
    assert m and m.group(1) == 'base'
    assert cti.ROLE_TASKS.match(FLAT_FILE) is None


def test_role_includes_bare_own_file_or_full_shared_path(tmp_path):
    (tmp_path / 'roles' / 'r' / T).mkdir(parents=True)
    (tmp_path / 'roles' / 'r' / T / 'one.yaml').write_text('---\n')
    (tmp_path / T / 'common').mkdir(parents=True)
    (tmp_path / FLAT_FILE).write_text('---\n')
    assert cti.role_include_ok(tmp_path, 'r', 'one.yaml')                    # this role's own file, bare
    assert cti.role_include_ok(tmp_path, 'r', FLAT_FILE)                     # a shared file, full path (plan PR 10)
    assert not cti.role_include_ok(tmp_path, 'r', 'missing.yaml')
    assert not cti.role_include_ok(tmp_path, 'r', '/'.join((T, 'one.yaml')))  # own file by a path: not how it resolves
    assert not cti.role_include_ok(tmp_path, 'r', '/'.join((T, 'common', 'missing.yaml')))
    assert not cti.role_include_ok(tmp_path, 'r', '/'.join(('common', 'x.yaml')))


def test_the_repo_passes(capsys):
    assert cti.main() == 0, capsys.readouterr().out

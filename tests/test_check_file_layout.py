"""scripts/check_file_layout.py: files/ and templates/ sorted by app, and no path to a file that is not there.

Fake paths are joined at run time: the checker flags any literal path in the repo that does not exist.
"""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    'check_file_layout', Path(__file__).resolve().parent.parent / 'scripts' / 'check_file_layout.py')
cfl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cfl)

F, T = 'files', 'templates'
SORTED = '/'.join((F, 'app', 'x.py'))
LOOSE = '/'.join((F, 'x.py'))
ROLE = 'roles/r/'


def test_only_files_directly_in_the_two_folders_are_loose():
    tracked = {SORTED, LOOSE, '/'.join((T, 'y.j2')), '/'.join((T, 'app', 'y.j2')), ROLE + LOOSE, 'scripts/x.py'}
    assert cfl.loose_files(tracked) == [LOOSE, '/'.join((T, 'y.j2'))]
    assert cfl.loose_files(cfl.LOOSE_FOR_NOW) == []


def test_a_missing_path_is_found_however_it_is_written():
    for line in (f'src: {LOOSE}', f"playbook_dir ~ '/{LOOSE}'", f'"{{{{ playbook_dir }}}}/{LOOSE} arg"', f'# see {LOOSE}.',
                 f'cmd: "{LOOSE} --x"'):
        assert cfl.missing_refs('a.yaml', line, {SORTED}) == [LOOSE], line
        assert cfl.missing_refs('a.yaml', line, {LOOSE}) == [], line


def test_other_folders_and_computed_names_are_left_alone():
    for line in (f'/opt/{LOOSE}', f'my{LOOSE}', 'src: "files/app/{{ name }}"', 'files/app/', 'files/<app>/x.py'):
        assert cfl.missing_refs('a.yaml', line, set()) == [], line


def test_a_role_may_name_its_own_files():
    tracked = {ROLE + LOOSE}
    assert cfl.missing_refs(ROLE + 'main.yaml', f'src: {LOOSE}', tracked) == []
    assert cfl.missing_refs('a.yaml', f'src: {LOOSE}', tracked) == [LOOSE]
    assert cfl.missing_refs('a.yaml', f'src: {ROLE}{LOOSE}', tracked) == []
    assert cfl.missing_refs('a.yaml', f'src: {ROLE}{F}/z.py', tracked) == [f'{ROLE}{F}/z.py']


def test_the_repo_passes(capsys):
    assert cfl.main() == 0, capsys.readouterr().out

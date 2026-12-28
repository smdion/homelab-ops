"""scripts/render_diff.py on a copy of this repo: a moved value is no difference, a changed one is."""
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import render_diff  # noqa: E402  (after the path insert)
from gen_host_steps import copy_tree  # noqa: E402


@pytest.fixture(scope='module')
def repo(tmp_path_factory):
    root = tmp_path_factory.mktemp('render') / 'repo'
    root.mkdir()
    copy_tree(ROOT, root)
    # a value a playbook loads from a file, and one built from it
    (root / 'vars/configs/moved.yaml').write_text('moved_value: 7\nbuilt: "{{ moved_value }}-{{ inventory_hostname_short }}"\n')
    (root / 'group_vars/pikvm.yaml').write_text('kept: "{{ 1 + 1 }}"\nneeds_a_fact: "{{ ansible_facts.kernel }}"\n')
    git = ['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@example.com']
    for args in (['init', '-q'], ['add', '-Af'], ['commit', '-qm', 'x']):
        subprocess.run([*git, *args], check=True)
    return root


def lines(repo, **options):
    return render_diff.compare(*render_diff.both_sides(repo, 'HEAD', limit='pikvm', **options))


def test_a_value_moved_from_a_loaded_file_to_group_vars_is_the_same_and_a_changed_one_is_not(repo):
    group_vars, config = repo / 'group_vars/pikvm.yaml', repo / 'vars/configs/moved.yaml'
    before = group_vars.read_text()
    group_vars.write_text(before + config.read_text())
    config.unlink()
    assert lines(repo, load=['vars/configs/moved.yaml']) == []

    group_vars.write_text(group_vars.read_text().replace('7', '8').replace('facts.kernel', 'facts.machine'))
    found = '\n'.join(lines(repo, load=['vars/configs/moved.yaml'], only=['moved_value', 'built', 'kept', 'needs_a_fact']))
    assert '== moved_value on ' in found and '-7' in found and '+8' in found
    assert '-"7-' in found and '+"8-' in found    # rendered, so what is built from it changed too
    assert 'ansible_facts.machine' in found       # not renderable here: the source is compared
    assert 'kept' not in found


def test_a_loaded_file_neither_side_has_is_refused(repo):
    with pytest.raises(SystemExit, match='neither side'):
        lines(repo, load=['vars/configs/typo.yaml'])


def test_differences_are_grouped_and_group_changes_shown():
    before = {'groups': {'all': ['a', 'b'], 'old': ['a']}, 'hosts': {'a': {'x': 1, 'y': [1]}, 'b': {'x': 1}, 'c': {}}}
    after = {'groups': {'all': ['a', 'b'], 'new': ['b']}, 'hosts': {'a': {'x': 2, 'y': [1]}, 'b': {'x': 2, 'z': None}}}
    assert render_diff.compare(before, after) == [
        '== new group new', '  + b', '== group gone old', '  - a', '== host gone: c',
        '== x on a, b', '  -1', '  +2', '== z (new) on b', '  +null']
    assert render_diff.compare(before, before) == []


def test_the_pikvm_group_exists():
    """The group the tests above change; a rename would make them compare nothing."""
    assert 'pikvm' in yaml.safe_dump(yaml.safe_load((ROOT / 'vars/definitions/hosts.yaml').read_text()))

"""scripts/check_playbook_steps.py: more than ten own steps need a reason in the header, and only then."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('check_playbook_steps', ROOT / 'scripts' / 'check_playbook_steps.py')
chk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chk)

REASON = '# More than ten steps, kept here: nothing else uses them.\n'


def _playbook(steps, head=''):
    return '---\n# Category: Maintain\n' + head + '- hosts: all\n  tasks:\n' + '    - ansible.builtin.command: "true"\n' * steps


def test_more_than_ten_steps_need_a_reason():
    assert chk.problem('x.yaml', _playbook(10)) is None
    assert '11 steps' in chk.problem('x.yaml', _playbook(11))
    assert chk.problem('x.yaml', _playbook(11, REASON)) is None


def test_a_reason_that_is_not_needed_any_more_goes():
    assert 'can go' in chk.problem('x.yaml', _playbook(10, REASON))


def test_what_counts_as_a_step():
    blocks = [{'block': [{'ansible.builtin.command': 'a'}, {'ansible.builtin.include_tasks': 'b'}],
               'rescue': [{'ansible.builtin.set_fact': {}}, {'ansible.builtin.fail': {}}],
               'always': [{'block': [{'ansible.builtin.uri': {}, 'failed_when': False}]}]}]
    assert chk.own_steps(blocks) == 2
    assert chk.own_steps([{'ansible.builtin.include_role': {}}, {'ansible.builtin.assert': {}}, {'ansible.builtin.debug': {}}]) == 0
    assert chk.own_steps(None) == 0


def test_a_vault_value_does_not_stop_the_check():
    assert chk.problem('x.yaml', '---\n- hosts: all\n  vars:\n    a: !unsafe "{{ x }}"\n  tasks: []\n') is None

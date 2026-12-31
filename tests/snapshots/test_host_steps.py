"""Every machine can be set up from its definition, and what that does is written down in tests/snapshots/host_steps/.

scripts/gen_host_steps.py runs the real setup tasks for every definition with every module call recorded instead of run.
A failure here means a build of that machine would fail. A difference means the change does something else on that
machine than before: look at it, then run `python3 scripts/gen_host_steps.py` and commit the lists.
"""
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'filter_plugins')]

import gen_host_steps as steps  # noqa: E402  (after the path insert)
from definitions_views import resolve_profiles  # noqa: E402


def test_every_machine_can_be_set_up_and_the_lists_are_current():
    lists, errors = steps.collect()
    assert not errors, '\n'.join(errors)
    assert len(lists) > 10
    diff = steps.out_of_date(lists, ROOT / steps.LISTS)
    assert not diff, '\n'.join(['run python3 scripts/gen_host_steps.py and commit tests/snapshots/host_steps:', *diff])


def test_a_machine_gets_exactly_the_roles_it_lists():
    """hosts.yaml `roles` decides what is applied: each role's own step is there if, and only if, the role is listed."""
    marks = {'base': 'dest=/etc/apt/apt.conf.d/52homelab-unattended-upgrades',
             'firewall': 'community.general.ufw default=deny direction=incoming',
             'docker_host': 'systemd enabled=true name=docker '}
    hosts = resolve_profiles(yaml.safe_load((ROOT / 'vars/definitions/hosts.yaml').read_text())['host_model'])['hosts']
    listed = {h['hostname'].split('.')[0]: set(h['roles']) for h in hosts.values() if 'hostname' in h}
    lists = {p.stem: p.read_text() for p in (ROOT / steps.LISTS).glob('*.txt')}
    assert len(lists) > 10
    for role, mark in marks.items():
        assert {m for m, text in lists.items() if mark in text} == {m for m in lists if role in listed[m]}, role
    assert all(any(mark in text for text in lists.values()) for mark in marks.values())


def test_a_role_taken_off_the_list_is_not_applied():
    def change(tree):
        definitions = tree / 'vars/definitions/generated/vm_definitions.yaml'
        model = yaml.safe_load(definitions.read_text())
        vm = next(v for v in model['vm_definitions'].values() if v.get('vm_name') == 'sandbox')
        vm['roles'].remove('firewall')
        definitions.write_text(yaml.safe_dump(model, sort_keys=False))

    lists, errors = steps.collect(limit='sandbox*', change=change)
    assert not errors, errors
    assert lists['sandbox'] and not [line for line in lists['sandbox'] if 'ufw' in line]


def test_a_value_a_role_refuses_is_an_error():
    def change(tree):
        spec = tree / 'roles/firewall/meta/argument_specs.yaml'
        spec.write_text(spec.read_text().replace('type: int', 'type: dict'))

    _, errors = steps.collect(limit='sandbox*', change=change)
    assert any('firewall_ssh_port' in e for e in errors), errors


def test_a_firewall_rule_that_says_delete_is_removed():
    def change(tree):
        definitions = tree / 'vars/definitions/generated/vm_definitions.yaml'
        text = definitions.read_text()
        line = '        comment: netboot_proxy TFTP\n'
        assert text.count(line) == 1
        definitions.write_text(text.replace(line, line + '        delete: true\n'))

    lists, errors = steps.collect(limit='dev*', change=change)
    assert not errors, errors
    ufw = [line for line in lists['dev'] if line.startswith('community.general.ufw')]
    deleted = [line for line in ufw if 'delete=true' in line]
    assert len(deleted) == 1 and 'port=69 proto=udp' in deleted[0], ufw


def test_a_changed_added_or_removed_list_is_reported(tmp_path):
    for host in ('same', 'changed', 'gone'):
        (tmp_path / f'{host}.txt').write_text('apt name=x\n')
    diff = steps.out_of_date({'same': ['apt name=x'], 'changed': ['apt name=y'], 'new': ['ping']}, tmp_path)
    assert [line for line in diff if line[0] in '+-' and not line.startswith(('+++', '---'))] == [
        '-apt name=x', '+apt name=y', '-apt name=x', '+ping']


def test_lines():
    calls = [
        {'module': 'ansible.builtin.stat', 'args': {'path': '/a', 'get_checksum': True}, 'become': True},
        {'sends': 'abc'},
        {'module': 'ansible.builtin.copy', 'args': {'src': '/nowhere/x', 'dest': '/a', 'checksum': 'z'}, 'become': True},
        {'module': 'ansible.builtin.command', 'args': {'_raw_params': 'ls -l', '_uses_shell': True}, 'become': False},
        {'module': 'community.general.ufw', 'args': {'src': '10.0.0.0/24', 'port': 22, 'comment': None}, 'become': True}]
    assert steps.to_lines(calls) == ['copy content=abc dest=/a', 'command "ls -l" (not as root)',
                                     'community.general.ufw port=22 src=PRIVATE-IP/24']


def test_the_text_behind_a_hash_is_kept_per_path_with_the_machines_that_get_it():
    def calls(text):
        return [{'module': 'ansible.builtin.stat', 'args': {'path': '/etc/a', 'get_checksum': True}},
                {'sends': f'hash-{text}', 'text': f'{text}\nserver 10.0.0.9\n'},
                {'module': 'ansible.builtin.copy', 'args': {'src': '/nowhere/x', 'dest': '/etc/a'}},
                {'module': 'ansible.builtin.command', 'args': {'_raw_params': 'set -e\nrun  this\n'}}]

    files = steps.content_files({h: steps.texts(calls(t)) for h, t in (('one', 'x'), ('two', 'y'), ('three', 'x'))})
    assert files['content/etc/a'] == ['======== hash-x (one, three)', 'x', 'server PRIVATE-IP',
                                      '======== hash-y (two)', 'y', 'server PRIVATE-IP']
    script = files.pop('content/scripts/run-this')
    assert script[0].endswith('(one, three, two)') and script[1:] == ['set -e', 'run  this']
    # the hash in the script's line is the one its text is kept under
    assert script[0].split()[1] in steps.shown('set -e\nrun  this\n')


def test_a_changed_content_file_is_reported_with_its_lines(tmp_path):
    (tmp_path / 'content/etc').mkdir(parents=True)
    (tmp_path / 'content/etc/a.conf.txt').write_text('x\nold\n')
    diff = steps.out_of_date({'content/etc/a.conf': ['x', 'new']}, tmp_path)
    assert diff[0] == '--- content/etc/a.conf (committed)'
    assert diff[-2:] == ['-old', '+new']


def test_a_long_script_shows_its_first_real_line_and_changes_with_its_text():
    script = '#!/bin/sh\n# why\nset -e\n\nsystemctl restart x\n'
    assert steps.shown(script).startswith('<systemctl restart x ... ')
    assert steps.shown(script) != steps.shown(script + 'echo\n')

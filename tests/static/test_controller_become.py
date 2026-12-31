"""What runs on the controller never asks for root: Semaphore's container has no sudo, so such a step fails there.

A play with `become: true` hands it to its delegated tasks too. A job that was never started hides that (the VM renumbering,
found 2026-12-31), and so does a clean-up step with ignore_errors (the test VM that stayed on after a failed build).
"""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
# These run in Ansible itself
NO_ROOT = {'add_host', 'assert', 'debug', 'fail', 'group_by', 'import_role', 'include_role', 'include_vars', 'meta', 'pause',
           'set_fact'}
CONTROLLER = {'localhost', '127.0.0.1'}
PLAYBOOKS = sorted(p for p in ROOT.glob('*.yaml')
                   if '\n- name:' in p.read_text() and '\n  hosts:' in p.read_text())


class _Loader(yaml.SafeLoader):
    """Reads files with !unsafe and !vault too; their values do not matter here."""


_Loader.add_multi_constructor('!', lambda loader, suffix, node: None)


def as_root_on_the_controller(tasks, become, on, trail=()):
    """The tasks that run on the controller as root, followed through blocks and through includes with a fixed name."""
    for task in tasks or []:
        root, where = task.get('become', become), task.get('delegate_to', on)
        if 'block' in task:
            for key in ('block', 'rescue', 'always'):
                yield from as_root_on_the_controller(task.get(key), root, where, trail)
            continue
        module = next((k for k in task if '.' in k), '')
        name = module.split('.')[-1]
        if name in ('include_tasks', 'import_tasks'):
            path = task[module] if isinstance(task[module], str) else task[module].get('file', '')
            if (ROOT / path).is_file() and path not in trail:
                included = yaml.load((ROOT / path).read_text(), _Loader)  # noqa: S506 a SafeLoader
                yield from as_root_on_the_controller(included, root, where, (*trail, path))
        elif where in CONTROLLER and root is True and name not in NO_ROOT:
            yield ' > '.join((*trail, task.get('name', module)))


@pytest.mark.parametrize('path', PLAYBOOKS, ids=lambda p: p.name)
def test_no_step_on_the_controller_asks_for_root(path):
    found = set()
    for play in yaml.load(path.read_text(), _Loader):  # noqa: S506 a SafeLoader
        for section in ('pre_tasks', 'tasks', 'post_tasks'):
            found |= set(as_root_on_the_controller(play.get(section), play.get('become', False), play.get('hosts')))
    assert not found, 'add become: false to the step, or to the block around it'


def test_the_check_sees_a_delegated_step():
    step = {'name': 'Ask the API', 'ansible.builtin.uri': {}, 'delegate_to': 'localhost'}
    assert list(as_root_on_the_controller([step], True, 'pve')) == ['Ask the API']
    assert list(as_root_on_the_controller([{'block': [step], 'become': False}], True, 'pve')) == []
    assert list(as_root_on_the_controller([dict(step, delegate_to='core')], True, 'pve')) == []

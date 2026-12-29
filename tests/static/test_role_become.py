"""One rule for root in roles: a role sets become on its own tasks (or on the block around them) and never counts on the
play that includes it. Roles are included from plays that run as root and from plays that do not (update_systems.yaml,
deploy_stacks.yaml).
"""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
FILES = sorted(ROOT.glob('roles/*/tasks/*.yaml')) + sorted(ROOT.glob('roles/*/handlers/*.yaml'))
# These run in Ansible itself, or only open a network connection
NO_ROOT = {'assert', 'debug', 'fail', 'import_role', 'import_tasks', 'include_role', 'include_tasks', 'include_vars', 'meta',
           'pause', 'set_fact', 'wait_for', 'wait_for_connection'}


def _undecided(tasks, decided=False):
    for task in tasks or []:
        here = decided or 'become' in task
        if 'block' in task:
            for key in ('block', 'rescue', 'always'):
                yield from _undecided(task.get(key), here)
            continue
        module = next(key for key in task if '.' in key)
        if not here and module.split('.')[-1] not in NO_ROOT and task.get('delegate_to') != 'localhost':
            yield task['name']


@pytest.mark.parametrize('path', FILES, ids=lambda p: str(p.relative_to(ROOT / 'roles')))
def test_every_task_says_whether_it_needs_root(path):
    assert list(_undecided(yaml.safe_load(path.read_text()))) == []

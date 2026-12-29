"""ansible.builtin.uri never reports a change by itself, so a write through an API would be missing from the alert that lists
what a run changed (callback_plugins/change_log.py). Every request that is not a GET therefore says changed_when: true or
the answer that means a change, false for a login or a read that happens to be a POST.
"""

import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


class _Loader(yaml.SafeLoader):
    """Reads !vault and !unsafe values as plain text."""


_Loader.add_multi_constructor('!', lambda loader, suffix, node: 'tagged')


def _uri_tasks(node):
    if isinstance(node, list):
        for item in node:
            yield from _uri_tasks(item)
    elif isinstance(node, dict):
        if isinstance(node.get('ansible.builtin.uri'), dict):
            yield node
        for value in node.values():
            yield from _uri_tasks(value)


def test_every_api_write_says_whether_it_changed_something():
    names = subprocess.run(['git', 'ls-files', '*.yaml'], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
    seen, missing = 0, []
    for name in names:
        if name.startswith('tests/') or not (ROOT / name).exists() or 'ansible.builtin.uri:' not in (ROOT / name).read_text():
            continue
        for doc in yaml.load_all((ROOT / name).read_text(), Loader=_Loader):
            for task in _uri_tasks(doc):
                if str(task['ansible.builtin.uri'].get('method', 'GET')).upper() == 'GET':
                    continue
                seen += 1
                if 'changed_when' not in task:
                    missing.append('%s: %s' % (name, task.get('name')))
    assert seen > 40
    assert missing == []

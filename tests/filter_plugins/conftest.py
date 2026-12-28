"""Shared harness for the filter plugin tests.

render()         templates an expression with Ansible's own templar (ansible-core as pinned in
                 .github/requirements-ci.txt), with this repo's filter_plugins/ loaded, so a call site runs exactly as
                 a playbook would run it.
call_site()      the expression a playbook uses today, read from the YAML file (so a test always checks what the
                 playbook really says, not a copy).
as_data()        the value a consumer saw: plain data, or JSON text parsed.
frozen()         a result compared with the one stored in expected/<test file>.json, for results too long to write in
                 the test. The first ones were verified against the inline Jinja these filters replaced. After an
                 intended change: UPDATE_EXPECTED=1 pytest <test file>, then read the diff before committing it.
repo_vars()      the real definitions and config files of this repo (values that hold vault references stay
                 unrendered strings), for the "realistic input" cases.
"""

import copy
import json
import os
import sys
from pathlib import Path

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import filter_loader, init_plugin_loader
from ansible.template import Templar, trust_as_template

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))

init_plugin_loader()
filter_loader.add_directory(str(ROOT / 'filter_plugins'))


def render(expr, variables, templates=None):
    """Template ``expr`` with ``variables``; ``templates`` are extra variables that are themselves templates
    (a task's ``vars:`` programs), evaluated lazily as Ansible does."""
    variables = dict(variables)
    for name, text in (templates or {}).items():
        variables[name] = trust_as_template(text)
    return Templar(loader=DataLoader(), variables=variables).template(trust_as_template(expr))


def as_data(value):
    """Plain Python data: JSON text is parsed (the from_json / trim | from_json the callers applied)."""
    if isinstance(value, str):
        value = json.loads(value.strip())
    return json.loads(json.dumps(value))


@pytest.fixture
def frozen(request):
    """frozen(got, part=''): got as plain data, after comparing it with the stored result of this test (and part)."""
    path = Path(__file__).parent / 'expected' / (request.path.stem + '.json')

    def check(got, part=''):
        got, key = as_data(got), request.node.name + (' ' + part if part else '')
        stored = json.loads(path.read_text()) if path.exists() else {}
        if os.environ.get('UPDATE_EXPECTED'):
            stored[key] = got
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(stored, indent=1, sort_keys=True, ensure_ascii=False) + '\n')
        assert key in stored, '%s has no result for "%s" (see frozen() in conftest.py)' % (path.name, key)
        assert got == stored[key]
        return got
    return check


def _walk(node, key, out):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key and isinstance(v, str):
                out.append(v)
            _walk(v, key, out)
    elif isinstance(node, list):
        for v in node:
            _walk(v, key, out)


def call_site(path, key, marker):
    """The one value of ``key`` in ``path`` that contains ``marker`` (e.g. the filter name)."""
    found = []
    _walk(yaml.safe_load((ROOT / path).read_text()), key, found)
    found = [v for v in found if marker in v]
    assert len(found) == 1, '%s: %d values of %s contain %r' % (path, len(found), key, marker)
    return found[0]


def _load(rel):
    return yaml.safe_load((ROOT / rel).read_text()) or {}


@pytest.fixture(scope='session')
def repo_vars_cached():
    out = {}
    for rel in ('vars/definitions/vm_definitions.yaml', 'vars/definitions/host_definitions.yaml',
                'vars/definitions/derived_definitions.yaml', 'vars/definitions/container_definitions.yaml',
                'vars/configs/guacamole.yaml', 'vars/configs/beszel.yaml',
                'vars/configs/pve_platform.yaml'):
        out.update(_load(rel))
    out.update({k: v for k, v in _load('group_vars/all/00_main.yaml').items() if k == 'beszel_agent_port'})
    return out


@pytest.fixture
def repo_vars(repo_vars_cached):
    """A fresh copy of the repo's real definitions/configs (vault references stay plain strings)."""
    return copy.deepcopy(repo_vars_cached)


def short(host):
    return str(host).split('.')[0]


def inventory_from_definitions(vm_definitions, host_definitions):
    """An inventory ``groups`` dict that agrees with the definitions' inventory_groups (hosts get a '.lan' suffix)."""
    groups = {'all': []}
    for defs, use_hostname in ((vm_definitions, False), (host_definitions, True)):
        for key, d in defs.items():
            if not isinstance(d, dict) or 'inventory_groups' not in d or isinstance(d['inventory_groups'], str):
                continue
            name = short(d.get('vm_hostname') or key) if use_hostname else key
            host = name + '.lan'
            groups['all'].append(host)
            for g in d['inventory_groups']:
                groups.setdefault(g, []).append(host)
    return groups

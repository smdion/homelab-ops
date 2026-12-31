"""The Proxmox API address and token header are built in two files only; everything else uses pve_api_base / _pve.base.

group_vars/all/30_pve_platform.yaml builds them for the cluster, tasks/pve/resolve_pve_api.yaml for a standalone node.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BUILT_IN = {'group_vars/all/30_pve_platform.yaml', 'tasks/pve/resolve_pve_api.yaml'}
# https://<anything>/api2/json, or a token header put together from its parts
INLINE = re.compile(r'https://\S.*?/api2/json|PVEAPIToken=')


def _yaml_files():
    for pattern in ('*.yaml', 'tasks/**/*.yaml', 'roles/**/*.yaml', 'vars/**/*.yaml', 'group_vars/**/*.yaml'):
        yield from ROOT.glob(pattern)


def test_nothing_else_builds_the_api_address_or_header():
    found = []
    for path in _yaml_files():
        name = path.resolve().relative_to(ROOT).as_posix()    # group_vars/all holds links to vars/
        if name in BUILT_IN:
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if INLINE.search(line) and not line.lstrip().startswith('#'):
                found.append('%s:%d' % (name, number))
    assert not found, 'use pve_api_base / _pve.base (tasks/pve/resolve_pve_api.yaml): ' + ', '.join(found)


def test_the_pattern_finds_an_inline_address():
    assert INLINE.search('url: "https://{{ _pve.api_host }}:{{ pve_api_port }}/api2/json/version"')
    assert INLINE.search('Authorization: "PVEAPIToken={{ user }}!{{ id }}={{ secret }}"')
    assert not INLINE.search('url: "{{ _pve.base }}/version"')
    assert not INLINE.search('pve_api_path: "/api2/json/pools"')

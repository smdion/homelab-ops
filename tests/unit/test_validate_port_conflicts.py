"""scripts/validate_port_conflicts.py (remediation #26, #28).

The checker parses compose ports with service_catalog.split_port_mapping. It used to take the bind address of an
`ip:host:container` mapping as the host port: that container stopped being protected, and two containers bound to
one address on different ports were reported as a false conflict. The repo's real definitions must stay
conflict-free, so this test is also the checker's run in CI.
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts' / 'validate_port_conflicts.py'
_spec = importlib.util.spec_from_file_location('validate_port_conflicts', SCRIPT)
vpc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vpc)


@pytest.mark.parametrize('mapping,expected', [
    ('8080:80', ('8080', 'tcp')),
    ('53:53/udp', ('53', 'udp')),
    ('127.0.0.1:8080:80', ('8080', 'tcp')),      # was ('127.0.0.1', 'tcp')
    ('127.0.0.1:53:53/UDP', ('53', 'udp')),
    ('127.0.0.1::80', None),                     # random host port: nothing to collide with
    ('80', None),                                # container port only
    ('{{ vault_x }}:80', None),                  # unrendered Jinja
])
def test_parse_host_port(mapping, expected):
    assert vpc._parse_host_port(mapping) == expected


VMS = {'apps': {'stacks': ['a', 'b']}, 'other': {'stacks': ['c']}}


def _c(stack, *ports, profiles=None):
    compose = {'ports': list(ports)}
    if profiles:
        compose['profiles'] = profiles
    return {'stack': stack, 'compose': compose}


def _pairs(conflicts):
    return sorted((c['role'], c['host_port'], c['protocol'], tuple(sorted(x['name'] for x in c['containers'])))
                  for c in conflicts)


def test_bind_address_mappings():
    containers = {
        'x': _c('a', '127.0.0.1:8080:80'),
        'y': _c('b', '127.0.0.1:9090:90'),   # same address, other port: no conflict (was a false one)
        'z': _c('b', '8080:8080'),           # same host port as x: a real conflict (was missed)
    }
    assert _pairs(vpc.detect_conflicts(containers, VMS)) == [('apps', '8080', 'tcp', ('x', 'z'))]


def test_protocol_role_and_profiles():
    containers = {
        'dns_tcp': _c('a', '53:53'),
        'dns_udp': _c('b', '53:53/udp'),              # other protocol: no conflict
        'elsewhere': _c('c', '53:53'),                # other role: no conflict
        'p1': _c('a', '7000:7000', profiles=['one']),
        'p2': _c('b', '7000:7000', profiles=['two']),
    }
    stack_defs = {'a': {'profile_from': 'logs.role'}, 'b': {'profile_from': 'logs.role'}}
    hosts = {**VMS, 'apps': {**VMS['apps'], 'logs': {'role': 'one'}}}
    # p2's profile is not active on apps, so only an unprofiled clash would count.
    assert vpc.detect_conflicts(containers, hosts, stack_defs) == []
    # When the stack, or the host, does not say which, both are assumed active.
    both = [('apps', '7000', 'tcp', ('p1', 'p2'))]
    assert _pairs(vpc.detect_conflicts(containers, hosts)) == both
    assert _pairs(vpc.detect_conflicts(containers, VMS, stack_defs)) == both


def test_real_definitions_have_no_conflicts():
    proc = subprocess.run([sys.executable, str(SCRIPT), '--format', 'json'], capture_output=True, text=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout) == []


def test_a_folder_without_definitions_is_exit_2(tmp_path):
    proc = subprocess.run([sys.executable, str(SCRIPT), '--root', str(tmp_path)], capture_output=True,
                          text=True, timeout=60)
    assert proc.returncode == 2

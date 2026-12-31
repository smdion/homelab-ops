"""filter_plugins/inventory_model.py: the inventory built from the host model.

The real model test builds from vars/definitions/hosts.yaml with placeholder domains, so it checks shape and the rules.
tests/tasks/test_inventory_plugin.py loads it through the plugin.
"""

import inventory_model as im
import pytest
import yaml
from conftest import ROOT
from definitions_views import resolve_profiles

MODEL = {
    'inventory': {
        'group_children': {'docker': ['docker_stacks', 'docker_run'], 'empty_parent': ['nobody']},
        'empty_groups': ['parked'],
        'extra_hosts': {'localhost': {'groups': ['local'], 'vars': {'ansible_connection': 'local'}}},
    },
    'hosts': {
        'a': {'hostname': 'a', 'domain': 'local', 'ip': '10.0.0.1', 'roles': ['docker_stacks'],
              'groups': ['a', 'ubuntu', 'docker_stacks'], 'inventory': {'ansible_host': True}},
        'b': {'hostname': 'b', 'domain': 'ext', 'roles': ['docker_run'], 'groups': ['b', 'docker_run']},
        'c': {'hostname': 'c', 'domain': 'local', 'ip': '10.0.0.3', 'roles': ['docker_stacks']},  # no groups: out
        'd': {'hostname': 'd', 'unmanaged': 'hand-built', 'groups': ['d']},                         # unmanaged: out
    },
}


def build():
    return im.build_inventory(MODEL, 'lan', 'example')


def real_model():
    return resolve_profiles(yaml.safe_load((ROOT / 'vars/definitions/hosts.yaml').read_text())['host_model'])


def test_a_host_whose_profile_was_not_applied_is_refused():
    """It could get its groups from there, and would be missing from the inventory without a word."""
    model = {'profiles': {'p': {'groups': ['g'], 'roles': ['base']}}, 'hosts': {'x': {'hostname': 'x', 'profile': 'p'}}}
    with pytest.raises(ValueError, match='apply the profiles first.*x'):
        im.build_inventory(model, 'lan', 'example')
    assert im.build_inventory(resolve_profiles(model), 'lan', 'example')['groups'] == {'g': ['x.lan'],
                                                                                       'role_base': ['x.lan']}


def test_build_hosts_groups_children():
    inv = build()
    assert inv['hosts'] == {'a.lan': {'ansible_host': '10.0.0.1'}, 'b.example': {},
                            'localhost': {'ansible_connection': 'local'}}
    assert inv['groups']['ubuntu'] == ['a.lan']
    assert inv['groups']['role_docker_stacks'] == ['a.lan']
    assert inv['groups']['role_docker_run'] == ['b.example']
    assert inv['groups']['parked'] == [] and inv['groups']['nobody'] == []
    assert inv['children']['docker'] == ['docker_stacks', 'docker_run']
    assert 'd' not in inv['groups']


def test_flat_groups_expands_children():
    flat = im.flat_groups(build())
    assert flat['docker'] == ['a.lan', 'b.example']
    assert flat['empty_parent'] == []


def test_ansible_host_needs_ip():
    bad = {'hosts': {'x': {'hostname': 'x', 'groups': ['x'], 'inventory': {'ansible_host': True}}}}
    with pytest.raises(ValueError, match='no ip'):
        im.build_inventory(bad, 'lan', 'example')


def test_thresholds_become_health_vars():
    model = {'profiles': {'p': {'thresholds': {'cpu': {'page': False, 'load_multiplier': 3}, 'memory': {'warn': 70}}}},
             'hosts': {'x': {'hostname': 'x', 'groups': ['g'], 'profile': 'p',
                             'thresholds': {'memory': {'warn': 95, 'page': 96}, 'disk': {'warn': 60, 'page': 65}}},
                       'y': {'hostname': 'y', 'groups': ['g']}}}
    hosts = im.build_inventory(resolve_profiles(model), 'lan', 'example')['hosts']
    # the host's kind wins over the profile's; memory.page and cpu.page are Beszel's, so they set nothing here
    assert hosts == {'x.lan': {'health_cpu_load_multiplier': 3, 'health_mem_warn_pct': 95, 'health_disk_warn_pct': 60,
                               'health_disk_crit_pct': 65}, 'y.lan': {}}


def ordered(keys):
    hosts = {k: {'hostname': k, 'groups': ['g']} for k in 'abc'}
    model = {'inventory': {'group_order': {'g': keys, 'nogroup': ['a']}}, 'hosts': hosts}
    inv = im.build_inventory(model, 'lan', 'example')
    assert 'nogroup' not in inv['groups']
    return [h[0] for h in inv['groups']['g']]


def test_group_order():
    assert ordered(['c', 'a', 'b']) == ['c', 'a', 'b']
    assert ordered(['c']) == ['c', 'a', 'b']               # a host that isn't listed comes last, never lost
    assert ordered(['gone', 'b', 'b']) == ['b', 'a', 'c']  # a stale or doubled name breaks nothing


def test_the_real_group_order_names_every_host_of_its_group():
    model = real_model()
    for group, keys in model['inventory']['group_order'].items():
        members = [k for k, e in model['hosts'].items() if group in (e.get('groups') or [])]
        assert sorted(keys) == sorted(members), group


def test_real_model_builds():
    model = real_model()
    inv = im.build_inventory(model, 'lan', 'example')
    flat = im.flat_groups(inv)
    assert 'localhost' in inv['hosts'] and inv['hosts']['localhost'] == {'ansible_connection': 'local'}
    assert set(flat['docker']) == set(flat['docker_stacks']) | set(flat['docker_run'])
    assert all(h.endswith(('.lan', '.example')) or h == 'localhost' for h in inv['hosts'])
    for key, e in model['hosts'].items():
        if (e.get('inventory') or {}).get('ansible_host'):
            hvars = inv['hosts']['%s.%s' % (e['hostname'], 'example' if e.get('domain') == 'ext' else 'lan')]
            assert hvars['ansible_host'] == e['ip'], key
            assert set(hvars) <= {'ansible_host', *im.HEALTH_THRESHOLDS.values()}, key
    runners = flat['ledgr_runners']
    assert len(runners) == 4 and all(inv['hosts'][h]['health_cpu_load_multiplier'] == 3 for h in runners)


def test_every_play_names_a_group_that_exists():
    """Ansible only warns about an unknown name in `hosts:` and the run ends green with no host in it. The *_target
    groups are filled by add_host in the same run."""
    flat = im.flat_groups(im.build_inventory(real_model(), 'lan', 'example'))
    filled_at_run_time = {'bgw_syslog_ct', 'parked'}
    unknown = []
    for path in sorted(ROOT.glob('*.yaml')):
        plays = yaml.safe_load(path.read_text()) if '\n  hosts:' in path.read_text() else []
        for pattern in [p['hosts'] for p in plays if '{{' not in p.get('hosts', '{{')]:
            for name in pattern.replace(':!', ':').split(':'):
                if not (flat.get(name) or name == 'localhost' or name.endswith('_target') or name in filled_at_run_time):
                    unknown.append('%s: %s' % (path.name, name))
    assert unknown == []

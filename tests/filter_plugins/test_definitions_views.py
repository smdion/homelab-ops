"""filter_plugins/definitions_views.py: the host model v2 reproduces today's definitions exactly (plan PR 4).

The fixture is built from the real files (vars/definitions/*.yaml, vault references left as unrendered Jinja
strings). Each view computed from it must equal today's value: deep equality and key order. The three Jinja-derived
vars (stack_roles, host_roles, all_definitions) are rendered from vm_definitions.yaml with placeholder domains.
"""

import copy
import importlib.util
import json

import definitions_views as dv
import jsonschema
import pytest
from conftest import ROOT

_spec = importlib.util.spec_from_file_location('check_definitions', ROOT / 'scripts' / 'check_definitions.py')
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

SCHEMA = json.loads((ROOT / 'scripts' / 'schemas' / 'host_model_v2.schema.json').read_text())
VIEWS = ['vm_definitions', 'host_definitions', 'pve_definitions', 'vip_definitions', 'ha_resources',
         'pve_pool_exclude_vmids', 'stack_roles', 'host_roles', 'all_definitions']


@pytest.fixture(scope='module')
def result():
    return check.run()


@pytest.mark.parametrize('view', VIEWS)
def test_view_equals_today(result, view):
    problems, results, _ = result
    mine = [p for p in problems if p.startswith(view + ':') or p.startswith(view + '.')]
    assert results.get(view) is True, '\n'.join(mine) or 'view not computed'


def test_no_other_problems(result):
    problems, _, v2 = result
    assert v2 is not None
    assert problems == []


def test_every_host_once(result):
    cur = check.legacy()
    hosts = result[2]['hosts']
    assert set(hosts) == set(cur['vm_definitions']) | set(cur['host_definitions']) | set(cur['pve_definitions'])


# ── schema rules ─────────────────────────────────────────────────────────────────────────────────────────────────

def _errors(doc):
    return [e.message for e in jsonschema.Draft202012Validator(SCHEMA).iter_errors(doc)]


def _one(**host):
    base = {'hostname': 'h1', 'platform': 'pve_vm', 'roles': []}
    base.update(host)
    return {'hosts': {'h1': base}}


def test_schema_accepts_minimal_host():
    assert _errors(_one()) == []


def test_schema_role_needs_its_block():
    assert _errors(_one(roles=['docker_stacks']))


def test_schema_block_needs_its_role():
    assert _errors(_one(docker_stacks={'stacks': ['infra']}))


def test_schema_rejects_unknown_field():
    assert _errors(_one(vm_cores=4))


def test_schema_rejects_unknown_role():
    assert _errors(_one(roles=['bootstrap']))


def test_schema_pve_node_needs_ip():
    assert _errors(_one(platform='bare_metal', roles=['pve_node'], pve_node={}))
    assert _errors(_one(platform='bare_metal', roles=['pve_node'], pve_node={}, ip='10.0.0.1')) == []


def test_schema_templated_numbers():
    ok = _one(roles=['pve_guest'], pve_guest={'vmid': '{{ (vm_test_slot_base + 1) | int }}', 'cores': 2})
    assert _errors(ok) == []
    assert _errors(_one(roles=['pve_guest'], pve_guest={'vmid': 'four hundred'}))


# ── derivations on small inputs ──────────────────────────────────────────────────────────────────────────────────

def _v2(**hosts):
    return {'hosts': hosts}


def test_fqdn_derived_and_override():
    v = dv.definitions_views(_v2(
        a={'hostname': 'a', 'platform': 'pve_vm', 'roles': ['pve_guest'], 'pve_guest': {'vmid': 1}},
        b={'hostname': 'b', 'domain': 'ext', 'platform': 'cloud', 'roles': []},
        c={'fqdn': 'c{{ i }}.{{ vault_vm_search_domain }}', 'platform': 'pve_vm', 'roles': ['pve_guest'],
           'pve_guest': {'vmid': 2}}))
    assert v['vm_definitions']['a']['vm_hostname'] == 'a.{{ vault_vm_search_domain }}'
    assert v['host_definitions']['b']['vm_hostname'] == 'b.{{ vault_domain_ext }}'
    assert v['vm_definitions']['c']['vm_hostname'] == 'c{{ i }}.{{ vault_vm_search_domain }}'


def test_pool_exclusion_rule():
    node = {'platform': 'bare_metal', 'roles': ['pve_node'], 'pve_node': {}, 'ip': 'x'}
    guest = {'platform': 'pve_vm', 'roles': ['pve_guest']}
    v = dv.definitions_views(_v2(
        n1=dict(node, hostname='n1'),
        n2=dict(node, hostname='n2', pve_node={'standalone': True}),
        keep=dict(guest, hostname='keep', pve_guest={'vmid': 300, 'node': 'n1'}, backup={'pbs': 'pool'}),
        out=dict(guest, hostname='out', pve_guest={'vmid': 200, 'node': 'n1'}, backup={'none': 'disposable'}),
        alone=dict(guest, hostname='alone', pve_guest={'vmid': 900, 'node': 'n2'}, backup={'none': 'x'}),
        tagged=dict(guest, hostname='tagged', pve_guest={'vmid': 1300, 'node': 'n1', 'vlan_tag': 1683},
                    backup={'none': 'x'})))
    assert v['pve_pool_exclude_vmids'] == [200]


def test_ha_from_guest_and_hardware_blocks():
    v = dv.definitions_views(_v2(
        g={'hostname': 'g', 'platform': 'pve_vm', 'roles': ['pve_guest'],
           'pve_guest': {'vmid': 400, 'ha': {'state': 'started'}}},
        hw={'hostname': 'hw', 'platform': 'pve_vm', 'roles': ['pve_hardware'],
            'pve_hardware': {'vmid': 602, 'cores': 2, 'ha': {'state': 'started'}}}))
    assert v['ha_resources'] == [{'vmid': 400, 'name': 'g', 'state': 'started'},
                                 {'vmid': 602, 'name': 'hw', 'state': 'started'}]
    assert 'ha' not in v['host_definitions']['hw']['vm_hardware']


def test_legacy_builder_refuses_unmapped_field():
    with pytest.raises(ValueError, match='unmapped field'):
        dv.definitions_v2_from_legacy({'x': {'vm_hostname': 'x.{{ vault_vm_search_domain }}', 'vm_id': 1,
                                             'surprise': True}}, {})


def test_legacy_builder_refuses_overlapping_keys():
    h = {'vm_hostname': 'x.{{ vault_vm_search_domain }}'}
    with pytest.raises(ValueError, match='both'):
        dv.definitions_v2_from_legacy({'x': dict(h, vm_id=1)}, {'x': h})


def test_merge_order_conflict_is_an_error():
    with pytest.raises(ValueError, match='inconsistently'):
        dv._merge_order(['a', 'b'], ['b', 'a'])


def test_views_do_not_mutate_input(result):
    v2 = copy.deepcopy(result[2])
    dv.definitions_views(v2, 'l', 'e')
    assert v2 == result[2]

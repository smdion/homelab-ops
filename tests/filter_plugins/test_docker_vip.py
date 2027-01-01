"""docker_vip (vars/definitions/definition_views.yaml): the address, priority and state keepalived gets on a host."""
from pathlib import Path

import yaml
from conftest import render

VIEWS = yaml.safe_load((Path(__file__).resolve().parents[2] / 'vars/definitions/definition_views.yaml').read_text())
ROLES = {'core.lan': 'core', 'core.example': 'core', 'spare.lan': 'core', 'apps.lan': 'apps'}


def vip(host, injected=None, host_vip=None):
    variables = {'inventory_hostname': host, 'host_key': 'core', 'host_roles': ROLES,
                 'host_vip': {'vip': '10.0.0.5', 'vrrp_instance': 'DOCKER_CORE', 'vrrp_router_id': 52}
                 if host_vip is None else host_vip,
                 'vault_docker_vrrp_priorities': {'core': 100, 'spare': 90, 'apps': 100},
                 'docker_test_vip_offsets': {'core': 240}, 'ansible_facts': {'default_ipv4': {'address': '10.0.0.30'}}}
    if injected is not None:
        variables['_role_injected'] = injected
    templates = {'_docker_vip_priorities': VIEWS['_docker_vip_priorities']}
    return {key: render(text, variables, templates) for key, text in VIEWS['docker_vip'].items()}


def test_the_highest_priority_holds_the_address():
    assert vip('core.lan') == {'role': 'core', 'address': '10.0.0.5', 'instance': 'DOCKER_CORE', 'router_id': 52,
                               'priority': 100, 'state': 'MASTER'}
    assert (vip('spare.lan')['priority'], vip('spare.lan')['state']) == (90, 'BACKUP')


def test_a_host_without_a_priority_waits():
    got = vip('new.lan', injected=False)
    assert (got['priority'], got['state']) == (50, 'BACKUP')


def test_a_test_vm_holds_the_address_on_its_own_subnet():
    got = vip('test-vm0.lan', injected=True)
    assert (got['address'], got['priority'], got['state']) == ('10.0.0.240', 100, 'MASTER')


def test_a_host_without_a_vip_has_no_address():
    assert vip('apps.lan', host_vip={})['address'] == ''

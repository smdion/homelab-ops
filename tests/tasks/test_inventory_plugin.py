"""inventory_plugins/homelab_definitions.py, loaded by the real ansible-inventory (plan PR 8)."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from ansible.parsing.vault import VaultLib, VaultSecret

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import definitions  # noqa: E402

PASSWORD = 'test-only'
MODEL = {'host_model': {
    'inventory': {'group_children': {'docker': ['stacks']}, 'empty_groups': ['parked'], 'group_order': {'stacks': ['b', 'a']},
                  'extra_hosts': {'localhost': {'groups': ['local'], 'vars': {'ansible_connection': 'local'}}}},
    'hosts': {'a': {'hostname': 'a', 'ip': '10.0.0.1', 'groups': ['stacks'], 'roles': ['vip'],
                    'inventory': {'ansible_host': True}, 'docker_stacks': {'stacks': ['web', 'db']},
                    'vip': {'router_id': 5, 'address': '{{ vault_other }}'}},
              'b': {'hostname': 'b', 'domain': 'ext', 'groups': ['stacks']}}}}
STACKS = {'web': {'stack': {'description': 'w'}, 'containers': {'site': {'image': 'i', 'env': {'KEY': '{{ vault_other }}'}}}},
          'db': {'stack': {'description': 'd'}}}
SECRETS = {'vault_vm_search_domain': 'lan', 'vault_domain_ext': 'example', 'vault_other': '{{ vault_domain_ext }}'}


@pytest.fixture
def repo(tmp_path):
    for name in ('ansible.cfg', 'filter_plugins', 'inventory_plugins'):
        src = ROOT / name
        shutil.copytree(src, tmp_path / name) if src.is_dir() else shutil.copy(src, tmp_path / name)
    (tmp_path / 'inventory.yaml').write_text('---\nplugin: homelab_definitions\n')
    (tmp_path / 'password').write_text(PASSWORD)
    write(tmp_path)
    return tmp_path


def write(repo, model=MODEL, secrets=SECRETS):
    (repo / 'vars/definitions/stacks').mkdir(parents=True, exist_ok=True)
    for name, content in STACKS.items():
        (repo / f'vars/definitions/stacks/{name}.yaml').write_text(yaml.safe_dump(content))
    (repo / 'vars/definitions/hosts.yaml').write_text(yaml.safe_dump(model, sort_keys=False))
    vault = VaultLib([('default', VaultSecret(PASSWORD.encode()))])
    (repo / 'vars/secrets.yaml').write_bytes(vault.encrypt(yaml.safe_dump(secrets).encode()))


def load(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
    return subprocess.run(['ansible-inventory', '-i', 'inventory.yaml', '--list', *(args or ('--vault-password-file', 'password'))],
                          cwd=repo, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)


def test_hosts_groups_and_vars(repo):
    run = load(repo)
    assert run.returncode == 0, run.stderr
    data = json.loads(run.stdout)
    assert data['stacks']['hosts'] == ['b.example', 'a.lan']        # group_order
    assert data['docker']['children'] == ['stacks'] and data['role_vip']['hosts'] == ['a.lan']
    assert data['stack_web']['hosts'] == data['stack_db']['hosts'] == ['a.lan']
    # Ansible itself adds an empty ansible_local to every host while facts are not injected as variables
    lists = {host: {k: v for k, v in found.items() if k in definitions.NAMES}
             for host, found in data['_meta']['hostvars'].items()}
    hostvars = {host: {k: v for k, v in found.items() if k not in (*definitions.NAMES, 'ansible_local')}
                for host, found in data['_meta']['hostvars'].items()}
    by_name = [{k: found.pop(k) for k in definitions.WITH_DOMAINS} for found in hostvars.values()]
    assert by_name == [{'host_roles': {'a.lan': 'a', 'a.example': 'a'},
                        'stack_assignments': {'a.lan': ['web', 'db'], 'a.example': ['web', 'db']}}] * len(hostvars)
    assert hostvars['localhost'] == {'ansible_connection': 'local'}
    # every host, localhost too, has every global list; plain text, not __ansible_unsafe
    assert lists['localhost'] == lists['a.lan'] == lists['b.example'] == definitions.load(repo)
    assert lists['a.lan']['container_definitions'] == {'site': {'stack': 'web', 'image': 'i', 'env': {'KEY': '{{ vault_other }}'}}}
    assert hostvars['a.lan'] == {
        'ansible_host': '10.0.0.1', 'host_key': 'a', 'host_stacks': ['web', 'db'],
        'host_vip': {'vrrp_router_id': 5, 'vip': '{{ vault_other }}'},
        'host_definition': {'vm_hostname': 'a.{{ vault_vm_search_domain }}', 'roles': ['vip'], 'stacks': ['web', 'db']}}
    assert (hostvars['b.example']['host_stacks'], hostvars['b.example']['host_vip']) == ([], {})


def test_each_host_of_the_real_inventory_carries_the_entry_the_global_lists_hold():
    """Rendered by Ansible, as a play sees them: what V4 may read instead of the lists."""
    sys.path.insert(0, str(ROOT / 'scripts'))
    import render_diff
    names = ['host_key', 'host_definition', 'host_stacks', 'host_vip', 'all_definitions', 'stack_roles', 'vip_definitions']
    hosts = render_diff.both_sides(ROOT, 'HEAD', only=names)[1]['hosts']
    assert len(hosts) > 15
    for name, values in hosts.items():
        if name == 'localhost':
            assert [values[n] for n in names[:4]] == ['', {}, [], {}]      # the defaults in group_vars/all
            continue
        key = values['host_key']
        assert values['host_definition'] == values['all_definitions'][key], name
        assert values['host_stacks'] == values['stack_roles'].get(key, []), name
        assert values['host_vip'] == values['vip_definitions'].get(key, {}), name


@pytest.mark.parametrize('model,secrets,message', [
    (MODEL, {'vault_domain_ext': 'example'}, 'vault_vm_search_domain missing'),
    ({'host_model': {'hosts': {}}}, SECRETS, 'no hosts in'),
    ({'host_model': {'hosts': {'a': {'hostname': 'a', 'groups': ['a'], 'inventory': {'ansible_host': True}}}}}, SECRETS,
     'it has no ip'),
    ({'host_model': {'hosts': {'a': {**MODEL['host_model']['hosts']['a'], 'docker_stacks': {'stacks': ['web']}}}}}, SECRETS,
     'db: no machine runs it in hosts.yaml'),
])
def test_a_broken_source_stops_the_run(repo, model, secrets, message):
    write(repo, model, secrets)
    run = load(repo)
    assert run.returncode != 0 and message in run.stderr


def test_without_the_vault_password_it_fails_instead_of_running_on_no_hosts(repo):
    (repo / 'wrong').write_text('wrong')
    assert load(repo, '--vault-password-file', 'wrong').returncode != 0


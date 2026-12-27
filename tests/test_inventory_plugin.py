"""inventory_plugins/homelab_definitions.py, loaded by the real ansible-inventory (plan PR 8)."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from ansible.parsing.vault import VaultLib, VaultSecret

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = 'test-only'
MODEL = {'host_model': {
    'inventory': {'group_children': {'docker': ['stacks']}, 'empty_groups': ['parked'], 'group_order': {'stacks': ['b', 'a']},
                  'extra_hosts': {'localhost': {'groups': ['local'], 'vars': {'ansible_connection': 'local'}}}},
    'hosts': {'a': {'hostname': 'a', 'ip': '10.0.0.1', 'groups': ['stacks'], 'roles': ['vip'],
                    'inventory': {'ansible_host': True}},
              'b': {'hostname': 'b', 'domain': 'ext', 'groups': ['stacks']}}}}
SECRETS = {'vault_vm_search_domain': 'lan', 'vault_domain_ext': 'example', 'vault_other': '{{ vault_domain_ext }}'}


@pytest.fixture
def repo(tmp_path):
    for name in ('ansible.cfg', 'filter_plugins', 'inventory_plugins'):
        src = ROOT / name
        shutil.copytree(src, tmp_path / name) if src.is_dir() else shutil.copy(src, tmp_path / name)
    (tmp_path / 'vars/definitions').mkdir(parents=True)
    (tmp_path / 'inventory.yaml').write_text('---\nplugin: homelab_definitions\n')
    (tmp_path / 'password').write_text(PASSWORD)
    write(tmp_path)
    return tmp_path


def write(repo, model=MODEL, secrets=SECRETS):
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
    assert data['_meta']['hostvars'] == {'a.lan': {'ansible_host': '10.0.0.1'},   # plain text, not __ansible_unsafe
                                         'localhost': {'ansible_connection': 'local'}}


@pytest.mark.parametrize('model,secrets,message', [
    (MODEL, {'vault_domain_ext': 'example'}, 'vault_vm_search_domain missing'),
    ({'host_model': {'hosts': {}}}, SECRETS, 'no hosts in'),
    ({'host_model': {'hosts': {'a': {'hostname': 'a', 'groups': ['a'], 'inventory': {'ansible_host': True}}}}}, SECRETS,
     'it has no ip'),
])
def test_a_broken_source_stops_the_run(repo, model, secrets, message):
    write(repo, model, secrets)
    run = load(repo)
    assert run.returncode != 0 and message in run.stderr


def test_without_the_vault_password_it_fails_instead_of_running_on_no_hosts(repo):
    (repo / 'wrong').write_text('wrong')
    assert load(repo, '--vault-password-file', 'wrong').returncode != 0


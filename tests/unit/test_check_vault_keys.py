"""scripts/check_vault_keys.py: vault key hygiene without the vault password (plan PR 3).

A fake repo per test (no git, so the script scans every file under it): the real repo passes; a referenced key
missing from the example (the seeded vault_foo), a dead example key, a duplicate, a badly named key, an
unencrypted vault and a hand-written inventory each fail.
"""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('check_vault_keys', ROOT / 'scripts' / 'check_vault_keys.py')
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

VAULT = b'$ANSIBLE_VAULT;1.1;AES256\n6162\n'
ALLOW = """---
external_consumers:
  vault_ext_thing: "used outside the repo"
optional: [vault_opt_thing]
not_keys:
  vault_file: "a variable"
legacy_names: []
"""
EXAMPLE = """# example
vault_app_token: ""
# vault_db_password_main: ""
# vault_ext_thing: ""
# vault_opt_thing: ""
"""
PLAYBOOK = """- hosts: localhost
  vars:
    a: "{{ vault_app_token }}"
    b: "{{ vault_db_password_main }}"
    c: "{{ vault_file }}"
"""


def make_repo(tmp_path, example=EXAMPLE, playbook=PLAYBOOK, allow=ALLOW, secrets=VAULT,
              inventory=b'---\nplugin: homelab_definitions\n'):
    (tmp_path / 'vars').mkdir()
    (tmp_path / 'vars' / 'secrets.yaml.example').write_text(example)
    (tmp_path / 'vars' / 'vault_allowlist.yaml').write_text(allow)
    (tmp_path / 'vars' / 'secrets.yaml').write_bytes(secrets)
    (tmp_path / 'inventory.yaml').write_bytes(inventory)
    (tmp_path / 'site.yaml').write_text(playbook)
    return tmp_path


def test_clean_repo_passes(tmp_path):
    assert check.check(make_repo(tmp_path)) == []


def test_seeded_vault_foo_fails(tmp_path):
    problems = check.check(make_repo(tmp_path, playbook=PLAYBOOK + '    d: "{{ vault_foo }}"\n'))
    assert any('vault_foo is not listed' in p for p in problems)


def test_dead_example_key_fails(tmp_path):
    problems = check.check(make_repo(tmp_path, example=EXAMPLE + '# vault_old_unused: ""\n'))
    assert any('vault_old_unused is referenced by no file' in p for p in problems)


def test_duplicate_example_key_fails(tmp_path):
    problems = check.check(make_repo(tmp_path, example=EXAMPLE + 'vault_app_token: "again"\n'))
    assert any('vault_app_token is listed more than once' in p for p in problems)


def test_bad_name_fails(tmp_path):
    problems = check.check(make_repo(tmp_path, example=EXAMPLE + '# vault_Bad: ""\n',
                                     playbook=PLAYBOOK + '    e: "{{ vault_Bad }}"\n'))
    assert any('vault_Bad does not match' in p for p in problems)


def test_unencrypted_secrets_fails(tmp_path):
    problems = check.check(make_repo(tmp_path, secrets=b'vault_app_token: "plain"\n'))
    assert any('vars/secrets.yaml: committed without encryption' in p for p in problems)


@pytest.mark.parametrize('inventory', [
    b'all:\n  hosts: {}\n', b'[web]\nweb.example.com\n', b'[local]\nlocalhost ansible_connection=local\n', VAULT,
    b'plugin: homelab_definitions\nhosts: {web.example.com: {}}\n'])
def test_hand_written_inventory_fails(tmp_path, inventory):
    problems = check.check(make_repo(tmp_path, inventory=inventory))
    assert any('inventory.yaml: must hold only' in p for p in problems)


def test_allowlist_entry_missing_from_example_fails(tmp_path):
    allow = ALLOW.replace('optional: [vault_opt_thing]', 'optional: [vault_opt_thing, vault_ghost_key]')
    problems = check.check(make_repo(tmp_path, allow=allow))
    assert any('vault_ghost_key is allow-listed but not listed' in p for p in problems)


def test_the_repo_itself_passes():
    assert check.check(ROOT) == []

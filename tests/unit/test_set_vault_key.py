"""scripts/set_vault_key.py (plan S4): one key changes, everything else stays, and no value is shown."""

import io
import stat
import sys
from pathlib import Path

import pytest
import yaml
from ansible.parsing.vault import VaultLib, VaultSecret

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))

import set_vault_key  # noqa: E402

TEXT = '''---
# Domains
vault_domain_local: "home.local"   # used everywhere
vault_db_port: 3306

# Keys
vault_ssh_key: |
  line one
  line two
vault_db_password: 'old-secret'
vault_app_password: old-secret
vault_empty_one:
vault_node_map:
  a: 1
vault_last_key: "end"  # last
'''
LIB = VaultLib([('default', VaultSecret(b'pw'))])


@pytest.fixture
def vault(tmp_path, monkeypatch, capsys):
    path = tmp_path / 'secrets.yaml'
    path.write_bytes(LIB.encrypt(TEXT, secret=VaultSecret(b'pw')))
    path.chmod(0o644)
    (tmp_path / 'pass').write_text('pw\n')

    def run(*args, stdin=''):
        monkeypatch.setattr('sys.stdin', io.StringIO(stdin))
        before = path.read_bytes()
        rc = set_vault_key.main([*args, '--file', str(path), '--vault-password-file', str(tmp_path / 'pass')])
        out = ''.join(capsys.readouterr())
        if rc:
            assert path.read_bytes() == before  # a refusal never touches the file
        assert [p.name for p in tmp_path.iterdir() if p.name.startswith('.')] == []
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
        return rc, out, LIB.decrypt(path.read_bytes()).decode()

    return run


def test_replacing_a_value_changes_that_line_only(vault):
    rc, out, text = vault('vault_db_password', stdin='n"e\\w # $ecret: é\n')
    assert rc == 0 and 'ecret:' not in out
    assert yaml.safe_load(text)['vault_db_password'] == 'n"e\\w # $ecret: é'
    changed = [(a, b) for a, b in zip(TEXT.splitlines(), text.splitlines(), strict=True) if a != b]
    assert len(changed) == 1 and changed[0][0].startswith('vault_db_password')


@pytest.mark.parametrize('key,value', [
    ('vault_domain_local', 'x.example'), ('vault_ssh_key', 'one\ntwo\nthree\n'), ('vault_app_password', 'yes'),
    ('vault_empty_one', '12'), ('vault_last_key', 'z'),
])
def test_every_kind_of_scalar_can_be_replaced(vault, key, value):
    rc, _, text = vault(key, stdin=value + '\n')
    assert rc == 0
    old, new = yaml.safe_load(TEXT), yaml.safe_load(text)
    assert new.pop(key) == value and (old.pop(key), old)[1] == new
    assert [c for c in TEXT.splitlines() if c.startswith('#')] == [c for c in text.splitlines() if c.startswith('#')]
    assert '# used everywhere' in text and '# last' in text


def test_a_number_stays_a_number(vault):
    _, _, text = vault('vault_db_port', stdin='3307')
    assert yaml.safe_load(text)['vault_db_port'] == 3307


def test_add_alias_generate_delete(vault):
    rc, out, text = vault('vault_new_key', '--new', '--after', 'vault_ssh_key', stdin='v')
    assert rc == 0 and '(8 -> 9 keys)' in out
    assert list(yaml.safe_load(text)).index('vault_new_key') == 3

    rc, _, text = vault('vault_app_password', '--alias', 'vault_db_password')
    assert rc == 0 and yaml.safe_load(text)['vault_app_password'] == '{{ vault_db_password }}'

    rc, out, text = vault('vault_db_password', '--generate')
    value = yaml.safe_load(text)['vault_db_password']
    assert rc == 0 and len(value) == 32 and value not in out

    rc, _, text = vault('vault_app_password', '--empty')
    assert rc == 0 and yaml.safe_load(text)['vault_app_password'] == ''

    rc, _, text = vault('vault_ssh_key', '--delete')
    assert rc == 0 and 'line one' not in text and 'vault_ssh_key' not in yaml.safe_load(text)
    rc, _, text = vault('vault_last_key', '--delete')
    assert rc == 0 and yaml.safe_load(text)['vault_node_map'] == {'a': 1}


@pytest.mark.parametrize('value', ['\n  a: 1\n  b:\n    - x\n    - y: 2', '\n  - one\n  - two  # note', ' [a,\n  b]'])
def test_deleting_a_list_or_map_keeps_the_comment_after_it(value):
    text = f'vault_a_first: 1\nvault_b_nodes:{value}\n\n# Next part\nvault_c_last: 2\n'
    assert set_vault_key.delete_key(text, 'vault_b_nodes') == 'vault_a_first: 1\n\n# Next part\nvault_c_last: 2\n'


def test_a_reused_value_is_named_not_shown(vault):
    rc, out, _ = vault('vault_last_key', stdin='old-secret')
    assert rc == 0 and 'Same value as: vault_db_password, vault_app_password' in out and 'old-secret' not in out
    rc, out, _ = vault('--equal')
    assert out == 'vault_db_password = vault_app_password = vault_last_key\n'


@pytest.mark.parametrize('args,stdin,why', [
    (['vault_missing_key'], 'x', 'not in the vault'),
    (['vault_db_password', '--new'], 'x', 'already in the vault'),
    (['vault_Bad', '--new'], 'x', 'does not match'),
    (['vault_new_key', '--new', '--after', 'vault_nope_x'], 'x', 'not in the vault'),
    (['vault_node_map'], 'x', 'list or a map'),
    (['vault_db_password'], '', 'empty'),
    (['vault_db_password'], 'a{{b', 'template'),
    (['vault_db_password', '--generate', '8'], '', 'at least'),
    (['vault_db_password', '--alias', 'vault_db_password'], '', 'not another key'),
])
def test_refusals_leave_the_vault_alone(vault, args, stdin, why):
    rc, out, _ = vault(*args, stdin=stdin)
    assert rc == 1 and why in out


def test_a_wrong_password_or_a_plain_file_is_refused(vault, tmp_path):
    (tmp_path / 'pass').write_text('other\n')
    path = tmp_path / 'secrets.yaml'
    args = ['vault_db_password', '--generate', '--file', str(path), '--vault-password-file', str(tmp_path / 'pass')]
    before = path.read_bytes()
    assert set_vault_key.main(args) == 1 and path.read_bytes() == before
    path.write_text(TEXT)
    assert set_vault_key.main(args) == 1 and path.read_text() == TEXT


def test_an_edit_that_touches_another_key_is_refused():
    with pytest.raises(set_vault_key.Refused):
        set_vault_key.check_edit(TEXT, TEXT.replace('3306', '1').replace("'old-secret'", 'x'), 'vault_db_password', 'x')

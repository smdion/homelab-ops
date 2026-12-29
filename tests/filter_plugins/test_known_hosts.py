"""filter_plugins/known_hosts.py: what a key scan yields (output format: files/ssh/ssh_keyscan.sh). The use of
known_hosts_complete is covered in tests/static/test_attention_clear.py, on the playbook's own expression."""

from conftest import as_data, render

HOSTVARS = {'core.lan': {'ansible_host': '10.0.0.5'}, 'vps': {}}


def _scan(item, *lines, **extra):
    return dict({'item': item, 'stdout_lines': list(lines)}, **extra)


def _report(*results):
    return as_data(render('{{ results | keyscan_report(hostvars) }}', {'results': list(results), 'hostvars': HOSTVARS}))


def test_each_key_is_written_under_every_name_of_the_target():
    got = _report(_scan('core.lan', '# 10.0.0.5:22 SSH-2.0-x', '10.0.0.5 ssh-rsa AAA', '# 10.0.0.5:22 SSH-2.0-x',
                        '10.0.0.5 ssh-ed25519 BBB'))
    assert got == {'failed': [], 'partial': [], 'lines': [
        'core ssh-rsa AAA', 'core.lan ssh-rsa AAA', '10.0.0.5 ssh-rsa AAA',
        'core ssh-ed25519 BBB', 'core.lan ssh-ed25519 BBB', '10.0.0.5 ssh-ed25519 BBB']}


def test_a_target_with_one_name_gets_one_line():
    assert _report(_scan('vps', 'vps ssh-rsa AAA'))['lines'] == ['vps ssh-rsa AAA']
    assert _report(_scan('unknown', 'unknown ssh-rsa AAA'))['lines'] == ['unknown ssh-rsa AAA']   # not in the inventory


def test_no_key_is_failed_and_a_missing_type_is_partial():
    got = _report(_scan('core.lan', '#DROPPED rsa'), _scan('vps', 'vps ssh-rsa AAA', '#DROPPED ecdsa', '#DROPPED ed25519'),
                  _scan('empty', ''))
    assert got['failed'] == ['core.lan', 'empty']
    assert got['partial'] == ['vps (no ecdsa/ed25519)']


def test_a_scan_that_did_not_run_is_ignored():
    assert _report({'item': 'core.lan', 'skipped': True}) == {'lines': [], 'failed': [], 'partial': []}

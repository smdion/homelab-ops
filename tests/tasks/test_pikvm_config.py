"""vars/configs/apps/pikvm.yaml: its files, written by ansible-playbook into a scratch folder, and what the scripts do."""
import json
import subprocess

import pytest
import yaml
from test_backup_restore_tasks import ROOT, Env, debug

CONFIG = yaml.safe_load((ROOT / 'vars/configs/apps/pikvm.yaml').read_text())['app_config']
CHECKS = yaml.safe_load((ROOT / 'tasks/config/pikvm_check.yaml').read_text())


@pytest.fixture(scope='module')
def installed(tmp_path_factory):
    """The folder with the files of the config."""
    tmp = tmp_path_factory.mktemp('pikvm')
    tasks = [{'ansible.builtin.template': {'src': str(ROOT / 'templates' / file['src']), 'dest': file['dest'],
                                           'mode': file['mode']}} for file in CONFIG['files']]
    definitions = {}
    for name in ('pikvm_definitions', 'generated/derived_definitions'):
        definitions.update(yaml.safe_load((ROOT / 'vars/definitions' / (name + '.yaml')).read_text()))
    code, out = Env(tmp).run(tasks, dict(
        {k: definitions[k] for k in ('pikvm_definitions', 'pve_definitions', 'host_ips')}, pikvm_script_dir=str(tmp),
        pikvm_override_file=str(tmp / 'override.yaml'), pikvm_vnc_access_file=str(tmp / 'allowed-hosts.conf'),
        vault_ha_url='http://ha.example', vault_ha_bearer_token='t0ken'))
    assert code == 0, out
    return tmp, definitions['host_ips']


def test_the_installed_override_is_the_one_from_the_definitions(installed):
    override = yaml.safe_load((installed[0] / 'override.yaml').read_text())
    assert override['kvmd']['gpio']['scheme']['sentinel_button']['driver'] == 'select_sentinel'
    assert override['kvmd']['gpio']['drivers']['on_defiance']['cmd'][2] == 'on'
    assert override['vnc']['auth']['vencrypt']['enabled'] is False


def test_only_the_allowed_hosts_reach_the_vnc_port(installed):
    lines = (installed[0] / 'allowed-hosts.conf').read_text().splitlines()
    assert lines[-3:] == ['[Service]', 'IPAddressDeny=any', 'IPAddressAllow=localhost ' + installed[1]['apps']]


@pytest.mark.parametrize('rule', [True, False])
def test_the_vnc_server_only_runs_with_its_access_rule(tmp_path, rule):
    """An undo of a first run takes the rule away again: the port has no login, so the server goes off with it."""
    path = tmp_path / 'allowed-hosts.conf'
    if rule:
        path.write_text('[Service]\n')
    stub = tmp_path / 'systemctl'
    stub.write_text('#!/bin/sh\necho "$*" >> %s/calls\n' % tmp_path)
    stub.chmod(0o755)
    service = next(s for s in CONFIG['services'] if s['name'] == 'VNC server')
    done = subprocess.run(['/bin/sh', '-c', service['apply'].replace('{{ pikvm_vnc_access_file }}', str(path))],
                          env={'PATH': '%s:/usr/bin:/bin' % tmp_path}, capture_output=True, text=True, check=False)
    calls = (tmp_path / 'calls').read_text().splitlines()
    assert (done.returncode, calls) == ((0, ['daemon-reload', 'restart kvmd-vnc']) if rule
                                        else (1, ['disable --now kvmd-vnc']))


def test_a_new_source_config_restarts_both_services():
    files = {f['dest']: f.get('service') for f in CONFIG['files']}
    assert files['{{ pikvm_override_file }}'] == [s['name'] for s in CONFIG['services']]
    assert files['{{ pikvm_vnc_access_file }}'] == 'VNC server'


@pytest.mark.parametrize('buttons, found', [(['nas_button', 'ch0_button'], True), (['ch0_button'], False)])
def test_a_missing_source_button_is_noticed(tmp_path, buttons, found):
    """The answer of PiKVM's /gpio (kvmd 4.246): result.model.scheme.outputs has a key per button."""
    answer = {'ok': True, 'result': {'model': {'scheme': {'outputs': {b: {} for b in buttons}}}, 'state': {}}}
    until = next(task for task in CHECKS if task['name'] == 'Check that every source button is there')['until']
    code, out = Env(tmp_path).run([debug('found={{ %s }}' % until)], {
        '_pikvm_gpio': {'rc': 0, 'stdout': json.dumps(answer)}, 'pikvm_definitions': {'sources': [{'key': 'nas'}]}})
    assert code == 0 and 'found=%s' % found in out, out


@pytest.fixture
def curl(tmp_path):
    """run(script, *args, fail=''): the script with a stand-in curl; returns (exit code, the calls it made)."""
    log = tmp_path / 'calls'
    stub = tmp_path / 'curl'
    stub.write_text('#!/bin/bash\necho "$*" >> "%s"\n[ -z "$FAIL" ] || exit 22\n' % log)
    stub.chmod(0o755)

    def run(script, *args, fail=''):
        env = {'PATH': '%s:/usr/bin:/bin' % tmp_path, 'FAIL': fail}
        code = subprocess.run(['/bin/bash', str(script), *args], env=env, capture_output=True, check=False).returncode
        return code, log.read_text().splitlines() if log.exists() else []
    return run


def test_the_outlet_script(installed, curl):
    code, calls = curl(installed[0] / 'outlet', 'off', 'switch.a', 'switch.b')
    assert code == 0 and len(calls) == 2
    assert calls[0].endswith('-d {"entity_id": "switch.a"} http://ha.example/api/services/switch/turn_off')
    assert 't0ken' not in ' '.join(calls)        # on no command line
    assert (installed[0] / 'ha_header').read_text() == 'Authorization: Bearer t0ken\n'


def test_the_outlet_script_refuses_another_word(installed, curl):
    assert curl(installed[0] / 'outlet', 'True', 'switch.a') == (2, [])


def test_the_select_script_presses_the_link_first_and_stops_when_that_fails(installed, curl):
    script = installed[0] / 'select_source'
    code, calls = curl(script, 'ch3_button', 'ch6_button', fail='1')
    assert code != 0 and len(calls) == 1 and 'channel=ch3_button&wait=true' in calls[0]
    code, calls = curl(script, 'ch3_button', 'ch6_button')
    assert code == 0 and 'channel=ch6_button&wait=true' in calls[-1]

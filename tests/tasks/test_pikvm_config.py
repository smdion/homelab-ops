"""deploy_pikvm_config.yaml: its own file tasks, run by ansible-playbook into a scratch folder, and what the scripts do."""
import subprocess

import pytest
import yaml
from test_backup_restore_tasks import ROOT, Env, playbook_task

PLAYBOOK = 'deploy_pikvm_config.yaml'
FILE_TASKS = ['Install the script that selects a source on the second switch', 'Install the script that switches outlets',
              'Install the Home Assistant login of that script', 'Install override.yaml',
              'Let only the allowed hosts reach the VNC server']


@pytest.fixture(scope='module')
def installed(tmp_path_factory):
    """The folder the playbook's tasks wrote to."""
    tmp = tmp_path_factory.mktemp('pikvm')
    tasks = []
    for name in FILE_TASKS:
        task = playbook_task(PLAYBOOK, name)
        module = next(k for k in task if k in ('ansible.builtin.copy', 'ansible.builtin.template'))
        args = {k: v for k, v in task[module].items() if k not in ('owner', 'group')}
        if 'src' in args:
            args['src'] = str(ROOT / args['src'])
        tasks.append(dict(task, **{module: args}))
    definitions = {}
    for name in ('pikvm_definitions', 'derived_definitions'):
        definitions.update(yaml.safe_load((ROOT / 'vars/definitions' / (name + '.yaml')).read_text()))
    code, out = Env(tmp).run(tasks, dict(
        {k: definitions[k] for k in ('pikvm_definitions', 'pve_definitions', 'host_ips')}, pikvm_script_dir=str(tmp),
        _pikvm_override=str(tmp / 'override.yaml'), _pikvm_vnc_dropin=str(tmp / 'allowed-hosts.conf'),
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

"""maintain_host_config.yaml: the weekly comparison of every host with its definition.

The real playbook runs with --check against local hosts. Only the setup of a host (tasks/host/configure_host.yaml) and the
two writers (notify, log_mariadb) are stubs; the stub writers note what they were given.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PLAYBOOK_BIN = shutil.which('ansible-playbook') or str(Path(sys.executable).parent / 'ansible-playbook')
KEYS = {'notify': ['discord_name', 'discord_operation', 'discord_status', 'discord_fields'],
        'log_mariadb': ['log_table', 'log_application', 'log_hostname', 'log_type', 'log_subtype', 'log_status']}
SETUP = [
    {'name': 'Write a file', 'ansible.builtin.copy': {'content': 'new', 'dest': '{{ target }}', 'mode': '0600'},
     'when': 'state in ["differs", "breaks"]'},
    {'name': 'Keep the rules', 'ansible.builtin.set_fact': {'firewall_unnamed_rules': ['allow 3306/tcp']},
     'when': 'state == "open"'},
    {'name': 'Read what check mode skipped', 'ansible.builtin.fail': {'msg': 'x'}, 'when': 'state == "breaks"'},
]
GROUP_VARS = {'controller_fqdn': 'controller.example.test', 'semaphore_ext_url': 'https://semaphore.example.test',
              'discord_color_warning': 1, 'discord_color_failure': 2, 'discord_color_success': 3, '_is_semaphore': True,
              'ansible_become': False, 'ansible_connection': 'local', 'ansible_python_interpreter': sys.executable}


@pytest.fixture
def run(tmp_path):
    play = tmp_path / 'play'
    for folder in ('tasks/common', 'tasks/host', 'tasks/monitoring'):
        (play / folder).mkdir(parents=True)
    for name in ('maintain_host_config.yaml', 'tasks/monitoring/drift_report.yaml', 'tasks/common/maintenance_finish.yaml'):
        shutil.copy(ROOT / name, play / name)
    (play / 'tasks/common/resolve_semaphore_task.yaml').write_text('[]\n')
    (play / 'tasks/host/configure_host.yaml').write_text(yaml.safe_dump(SETUP))
    calls, target = tmp_path / 'calls.jsonl', tmp_path / 'target'
    for name, keys in KEYS.items():
        values = '{{ {' + ', '.join(f"'{k}': {k}" for k in keys) + '} | to_json }}'
        (play / f'tasks/common/{name}.yaml').write_text(yaml.safe_dump([{
            'name': 'write down the call', 'ansible.builtin.lineinfile': {
                'path': str(calls), 'create': True, 'insertafter': 'EOF', 'line': name + ' ' + values, 'mode': '0600'}}]))

    def go(states, *args):
        off = {'ansible_connection': 'ssh', 'ansible_host': '127.0.0.1', 'ansible_port': 1}
        stubs = tmp_path / 'bin'
        stubs.mkdir(exist_ok=True)
        (stubs / 'docker').write_text('#!/bin/sh\necho "infra|proxy|0.0.0.0:80->80/tcp"\n'
                                      'echo "|trial|0.0.0.0:8081->8080/tcp"\n')
        (stubs / 'docker').chmod(0o755)
        extra = {'off': off, 'container': {'host_stacks': ['infra']}}
        hosts = {f'{name}.example.test': dict(state=state, target=str(target), **extra.get(state, {}))
                 for name, state in states.items()}
        (play / 'inventory.yaml').write_text(yaml.safe_dump({'all': {'vars': GROUP_VARS, 'children': {
            'role_base': {'hosts': hosts}, 'proxmox': {}, 'parked': {},
            'on_demand': {'hosts': {h: None for h in hosts if h.startswith('demand')}}}}}))
        env = dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_CALLBACK_PLUGINS=str(ROOT / 'callback_plugins'),
                   ANSIBLE_CALLBACKS_ENABLED='change_log', ANSIBLE_FILTER_PLUGINS=str(ROOT / 'filter_plugins'),
                   ANSIBLE_TIMEOUT='5', PATH='%s:%s' % (stubs, os.environ['PATH']))
        env.pop('ANSIBLE_CONFIG', None)
        proc = subprocess.run([PLAYBOOK_BIN, '-i', 'inventory.yaml', 'maintain_host_config.yaml', *args], cwd=play, env=env,
                              capture_output=True, text=True, timeout=300, check=False)
        lines = calls.read_text().splitlines() if calls.exists() else []
        out = [(line.split(' ', 1)[0], json.loads(line.split(' ', 1)[1])) for line in lines]
        assert not target.exists()   # nothing is ever written on a host
        return (proc.returncode, {c['log_subtype']: c['log_status'] for kind, c in out if kind == 'log_mariadb'},
                {c['discord_operation']: ' '.join(f['value'] for f in c['discord_fields']) for kind, c in out if kind == 'notify'},
                proc.stdout + proc.stderr)
    return go


def test_a_difference_is_reported_and_written_down_in_check_mode(run):
    rc, rows, alerts, text = run({'core': 'differs', 'apps': 'same', 'demand': 'off'}, '--check')
    assert rc == 0, text
    assert rows == {'Config Drift': 'warning', 'Host Config Check': 'success'}
    assert list(alerts) == ['Config Drift'] and alerts['Config Drift'].startswith('**core** (1): Write a file ')


def test_a_firewall_rule_in_no_definition_is_a_difference(run):
    rc, rows, alerts, text = run({'core': 'open', 'apps': 'same'}, '--check')
    assert rc == 0 and rows['Config Drift'] == 'warning', text
    assert alerts['Config Drift'].startswith('**core** (1): Firewall rule in no definition: allow 3306/tcp')


def test_a_container_of_no_stack_with_an_open_port_is_a_difference(run):
    rc, rows, alerts, text = run({'core': 'container', 'apps': 'same'}, '--check')
    assert rc == 0 and rows['Config Drift'] == 'warning', text
    assert alerts['Config Drift'].startswith('**core** (1): Container of no stack opens a port: trial (8081/tcp)')


def test_no_difference_clears_the_row(run):
    rc, rows, alerts, text = run({'core': 'same', 'apps': 'same'}, '--check')
    assert (rc, rows, alerts) == (0, {'Config Drift': 'success', 'Host Config Check': 'success'}, {}), text


def test_a_host_that_cannot_be_compared_fails_the_run_and_clears_nothing(run):
    rc, rows, alerts, text = run({'core': 'same', 'apps': 'off'}, '--check')
    assert rc != 0 and rows == {'Host Config Check': 'failed'}, text
    assert alerts == {'Host Config Check': 'apps: no answer'}


def test_a_step_that_fails_is_named_and_the_other_hosts_are_still_compared(run):
    rc, rows, alerts, text = run({'core': 'breaks', 'apps': 'differs'}, '--check')
    assert rc != 0 and rows == {'Config Drift': 'warning', 'Host Config Check': 'failed'}, text
    assert alerts['Host Config Check'] == 'core: stopped at "Read what check mode skipped"'
    assert '**apps** (1): Write a file' in alerts['Config Drift']


def test_it_refuses_to_run_without_check_mode(run):
    rc, rows, alerts, text = run({'core': 'differs'})
    assert rc != 0 and rows == alerts == {} and 'Run it with --check' in text


def test_the_semaphore_job_passes_check():
    templates = yaml.safe_load((ROOT / 'vars/configs/semaphore_templates.yaml').read_text())
    jobs = [t for value in templates.values() if isinstance(value, list) for t in value
            if isinstance(t, dict) and t.get('playbook') == 'maintain_host_config.yaml']
    assert [json.loads(j['arguments']) for j in jobs] == [['--check']]

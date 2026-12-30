"""roles/docker_stacks/tasks/verify.yaml: a deploy fails when a container it started does not come up. The real tasks run
with ansible-playbook against localhost; `docker` is a stub that gives each container the state of STATES."""

import json
from pathlib import Path

import pytest
import yaml

from test_backup_restore_tasks import Env, debug, pytestmark  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
STUB = r'''#!/usr/bin/env python3
import json, os, sys
state = json.loads(os.environ['STATES']).get(sys.argv[-1])
if state is None:
    sys.exit(1)
print(state + ' 2026-12-30T20:14:51Z')
'''
NAME = 'Fail when a container this deploy started does not come up'


@pytest.fixture
def host(tmp_path):
    env = Env(tmp_path)
    (env.bin / 'docker').write_text(STUB)
    return env


def deploy(host, changes, states, **play_vars):
    task = next(t for t in yaml.safe_load((ROOT / 'roles/docker_stacks/tasks/verify.yaml').read_text()) if t['name'] == NAME)
    task['ansible.builtin.include_tasks'] = str(ROOT / 'tasks/docker/verify_app_containers.yaml')
    timeout = task['vars'].pop('_app_check_timeout')
    return host.run([debug('timeout=' + timeout), task], dict({
        'docker_stacks_deploy_report': [{'stack': 'home', 'changes': changes}, {'stack': 'infra', 'changes': []}],
        'docker_stacks_list': ['home', 'infra'], 'docker_stacks_test_mode': False,
        'container_definitions': {
            'homeassistant': {'stack': 'home', 'compose': {'labels': {'homelab.health_timeout': '600'}}},
            'elsewhere': {'stack': 'other', 'compose': {'labels': {'homelab.health_timeout': '900'}}},
            'unraid': {}},
        'docker_health_poll_timeout': 0, '_app_check_delay': 0}, **play_vars), env={'STATES': json.dumps(states)})


def test_the_started_containers_are_up(host):
    rc, out = deploy(host, ['homeassistant replaced', 'mosquitto created', 'mosquitto came from stack apps', 'old removed'],
                     {'homeassistant': 'running healthy', 'mosquitto': 'running no-check', 'other': 'running unhealthy'})
    assert rc == 0, out
    assert 'timeout=600' in out, out           # the longest label of the deployed stacks


@pytest.mark.parametrize('state', ['running unhealthy', 'running starting', 'restarting no-check', 'exited no-check', None])
def test_a_container_that_does_not_come_up_fails_the_deploy(host, state):
    rc, out = deploy(host, ['homeassistant replaced'], {} if state is None else {'homeassistant': state})
    assert rc != 0, out
    assert 'Deployed, but not every container came up: homeassistant is ' + (state or 'missing') in ' '.join(out.split()), out


def test_a_deploy_that_started_nothing_looks_at_nothing(host):
    rc, out = deploy(host, [], {})
    assert rc == 0, out

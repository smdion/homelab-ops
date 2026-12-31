"""tasks/docker/wait_container.yaml: a restarted container counts as back only when it really is.

The real task file runs in ansible-playbook with a stub docker that answers each look with the next listed state.
"""

from pathlib import Path

import pytest
import yaml

from test_backup_restore_tasks import Env, ROOT

INCLUDE = [{'ansible.builtin.include_tasks': 'tasks/docker/wait_container.yaml',
            'vars': {'_wait_container': 'app', '_wait_seconds': 3, '_wait_poll': 1}}]
CALLERS = {
    'maintain_crowdsec_bouncer.yaml': ['swag'],
    'deploy_homepage_config.yaml': ['homepage'],
    'tasks/monitoring/dozzle_sync.yaml': ['dozzle'],
    'tasks/config/restart_container.yaml': ['{{ _config_service.container }}'],
}


@pytest.mark.parametrize('states, ok', [
    (['running healthy'], True),
    (['running starting', 'running healthy'], True),
    (['running unhealthy'], False),
    (['exited unhealthy'], False),
    (['running nocheck T1', 'running nocheck T1'], True),
    (['running nocheck T1', 'running nocheck T2', 'running nocheck T3', 'running nocheck T4', 'running nocheck T5',
      'running nocheck T6'], False),                       # keeps restarting
    (['restarting nocheck T1'], False),
    (['Error: No such object: app'], False),
])
def test_wait(tmp_path, states, ok):
    env = Env(tmp_path)
    listed = tmp_path / 'states'
    listed.write_text('\n'.join(states) + '\n')
    count = tmp_path / 'count'
    docker = env.bin / 'docker'
    docker.write_text(f'#!/bin/sh\nn=$(cat {count} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {count}\n'
                      f'line=$(sed -n "${{n}}p" {listed}); [ -n "$line" ] || line=$(tail -n 1 {listed}); echo "$line"\n')
    docker.chmod(0o755)
    rc, out = env.run(INCLUDE)
    assert (rc == 0) == ok, out
    if not ok:
        assert 'app did not come back within 3 s' in ' '.join(out.split())
        assert states[-1].split()[0] in out


def _tasks(node):
    if isinstance(node, list):
        for item in node:
            yield from _tasks(item)
    elif isinstance(node, dict):
        yield node
        for key in ('pre_tasks', 'tasks', 'block', 'rescue', 'always'):
            yield from _tasks(node.get(key))


@pytest.mark.parametrize('path', CALLERS)
def test_callers_wait_for_what_they_restart(path):
    waits = [t['vars']['_wait_container'] for t in _tasks(yaml.safe_load((Path(ROOT) / path).read_text()))
             if t.get('ansible.builtin.include_tasks') == 'tasks/docker/wait_container.yaml'
             or (isinstance(t.get('ansible.builtin.include_tasks'), dict)
                 and t['ansible.builtin.include_tasks'].get('file') == 'tasks/docker/wait_container.yaml')]
    assert waits == CALLERS[path]

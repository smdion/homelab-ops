"""A host that loses its connection halfway: the plays that take the hosts one by one try again before they give up.

Ansible ends the whole run when the only host of a batch is unreachable, without rescue and without the later hosts.
"""
import re
from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import PLAYBOOK_BIN, Env

ROOT = Path(__file__).resolve().parents[2]

# An ssh that loses the connection (exit code 255) the first `drops` times, and then runs the command here
SSH = '''#!/bin/bash
echo call >> "%(log)s"
[ "$(wc -l < "%(log)s")" -le %(drops)d ] && exit 255
exec /bin/sh -c "${@: -1}"
'''


def _serial_plays():
    for name in ('backup_hosts.yaml', 'update_systems.yaml', 'deploy_stacks.yaml'):
        for play in yaml.safe_load((ROOT / name).read_text()):
            if play.get('serial') == 1:
                yield name, play


def test_every_play_that_goes_host_by_host_tries_a_lost_connection_again():
    plays = list(_serial_plays())
    assert len(plays) == 3
    for name, play in plays:
        assert play['vars'].get('ansible_ssh_retries') == '{{ serial_ssh_retries }}', name


def test_a_reboot_is_never_sent_twice():
    """The reboot cuts its own connection; with a retry the machine that just came back would reboot again."""
    def reboots(tasks):
        for task in tasks:
            for key in ('block', 'rescue', 'always'):
                yield from reboots(task.get(key) or [])
            if 'ansible.builtin.reboot' in task:
                yield task

    found = []
    for path in sorted((ROOT / 'tasks/update').glob('*.yaml')):
        for task in reboots(yaml.safe_load(path.read_text()) or []):
            found.append(path.name)
            assert (task.get('vars') or {}).get('ansible_ssh_retries') == 0, '%s: %s' % (path.name, task['name'])
    assert found == ['pikvm.yaml', 'pikvm.yaml', 'reboot.yaml']


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
@pytest.mark.parametrize('retries, reached', [(3, True), (0, False)])
def test_a_dropped_connection_does_not_end_the_run(tmp_path, retries, reached):
    env = Env(tmp_path)
    ssh = env.bin / 'droppy-ssh'
    ssh.write_text(SSH % {'log': tmp_path / 'ssh.log', 'drops': 2})
    ssh.chmod(0o755)
    local = env.inventory.read_text().splitlines()[1]
    env.inventory.write_text('[far]\nfirst ansible_connection=ssh ansible_ssh_executable=%s %s\n%s\n' % (
        ssh, re.search('ansible_python_interpreter=.*', local).group(), local.replace('localhost', 'later')))
    rc, out = env.run([{'name': 'Work', 'ansible.builtin.command': 'true'}], hosts='far',
                      play_vars={'ansible_ssh_retries': '{{ serial_ssh_retries }}', 'serial_ssh_retries': retries},
                      env={'ANSIBLE_PIPELINING': 'true'})
    assert (rc == 0) is reached, out
    assert ('changed: [later]' in out) is reached, out

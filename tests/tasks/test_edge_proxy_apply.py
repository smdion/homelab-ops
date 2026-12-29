"""deploy_edge_proxy.yaml Play 1: an apply that fails puts every custom file back as it was.

The real block runs in ansible-playbook on localhost, with small templates, a scratch custom dir and a stub docker
whose nginx -t passes or fails.
"""

import yaml
import pytest

from test_backup_restore_tasks import Env, ROOT

FILES = ['root_top.conf', 'http_top.conf', 'server_proxy.conf']


def run(tmp_path, nginx_rc, apply=True, broken_template=False):
    env = Env(tmp_path)
    templates = env.dir / 'templates' / 'edge_proxy'
    templates.mkdir(parents=True)
    for name in FILES:
        (templates / f'{name}.j2').write_text(f'new {name}\n')
    if broken_template:
        (templates / 'server_proxy.conf.j2').write_text('{{ not_defined_anywhere }}\n')
    live = tmp_path / 'custom'
    live.mkdir()
    (live / 'root_top.conf').write_text('old root\n')
    (live / 'http_top.conf').write_text('old http\n')      # server_proxy.conf does not exist yet
    log = tmp_path / 'nginx.log'
    docker = env.bin / 'docker'
    docker.write_text(f'#!/bin/sh\necho "$*" >> {log}\ncase "$*" in *"nginx -t"*) exit {nginx_rc} ;; esac\n')
    docker.chmod(0o755)

    play = yaml.safe_load((ROOT / 'deploy_edge_proxy.yaml').read_text())[0]
    tasks = play['tasks']
    block = tasks[1]
    for task in block['block']:
        for arg in ('owner', 'group'):
            task.get('ansible.builtin.template', {}).pop(arg, None)    # an unprivileged test cannot chown
    block['always'] = [{'name': 'Finish', 'ansible.builtin.fail': {'msg': 'finished as failed'},
                        'when': 'maintenance_failed'}]
    play_vars = dict(play['vars'], edge_proxy_custom_dir=str(live), edge_proxy_files=FILES,
                     edge_proxy_container='npm', edge_proxy_backup_root=str(tmp_path / 'saved'), edge_apply=apply)
    rc, out = env.run(tasks, play_vars=play_vars)
    return rc, out, {p.name: p.read_text() for p in live.iterdir()}, log.read_text() if log.exists() else ''


OLD = {'root_top.conf': 'old root\n', 'http_top.conf': 'old http\n'}
NEW = {name: f'new {name}\n' for name in FILES}


def test_apply_writes_and_reloads(tmp_path):
    rc, out, live, log = run(tmp_path, nginx_rc=0)
    assert rc == 0, out
    assert live == NEW
    assert 'nginx -s reload' in log


@pytest.mark.parametrize('case', [{'nginx_rc': 1}, {'nginx_rc': 0, 'broken_template': True}])
def test_a_failed_apply_restores_everything_and_does_not_reload(tmp_path, case):
    rc, out, live, log = run(tmp_path, **case)
    assert rc != 0 and 'finished as failed' in out, out
    assert live == OLD                       # changed files back, the added one gone, no dated copies
    assert 'reload' not in log


def test_report_only_writes_nothing(tmp_path):
    rc, out, live, log = run(tmp_path, nginx_rc=0, apply=False)
    assert rc == 0, out
    assert live == OLD
    assert not (tmp_path / 'saved').exists()
    assert 'reload' not in log
    assert 'an apply would change: root_top.conf, http_top.conf, server_proxy.conf' in ' '.join(out.split())

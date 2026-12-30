"""tasks/config/deploy.yaml: save, write, test, restart; any failure puts every file back as it was.

The real task file runs in ansible-playbook on localhost with two services, small templates and a stub docker. The stub
answers per command: `test one`, `restart one` and `ready one` succeed unless they are listed to fail. A command listed
as "ready one!new" fails only while the live file of that service is the new one, as a config that starts and then dies.
"""
import os
import re
from pathlib import Path

import pytest
import yaml

from test_backup_restore_tasks import Env, ROOT

OLD = {'one.conf': 'old one\n', 'two.conf': 'old two\n'}
NEW = {'one.conf': 'new one\n', 'two.conf': 'new two\n', 'extra.conf': 'new extra\n'}   # extra.conf is not there yet


def run(tmp_path, fails=(), broken_template=False, live=OLD, check=False):
    env = Env(tmp_path)
    templates = env.dir / 'templates'
    templates.mkdir()
    folder = tmp_path / 'live'
    folder.mkdir()
    for name, text in live.items():
        (folder / name).write_text(text)
    for name, text in NEW.items():
        (templates / f'{name}.j2').write_text(text)
    if broken_template:
        (templates / 'two.conf.j2').write_text('{{ not_defined_anywhere }}\n')
    log = tmp_path / 'calls'
    stub = [f'#!/bin/sh\necho "$*" >> {log}\n']
    for call in fails:
        command, _, only = call.partition('!')
        service = command.split()[-1]
        test = f'grep -q {only} {folder}/{service}.conf && ' if only else ''
        stub.append(f'[ "$*" = "{command}" ] && {{ {test}{{ echo "bad {service}" >&2; exit 1; }}; }}\n')
    docker = env.bin / 'docker'
    docker.write_text(''.join(stub) + 'exit 0\n')
    docker.chmod(0o755)

    owner = {'owner': str(os.getuid()), 'group': str(os.getgid()), 'mode': '0644'}
    config = {
        'title': 'App', 'log_type': 'Local', 'hosts': 'localhost',
        'files': [dict(owner, src=f'{name}.j2', dest=str(folder / name), service='two' if name == 'two.conf' else 'one',
                       **({'secret': True} if name == 'two.conf' else {})) for name in NEW],
        'services': [{'name': 'one', 'test': 'docker test one', 'apply': 'docker restart one', 'ready': 'docker ready one'},
                     {'name': 'two', 'test': 'docker test two', 'apply': 'docker reload two'}]}
    rc, out = env.run(
        [{'ansible.builtin.include_tasks': 'tasks/config/deploy.yaml'},
         {'ansible.builtin.debug': {'msg': 'DETAIL {{ _config_detail }} END'}},
         {'ansible.builtin.fail': {'msg': 'finished as failed'}, 'when': 'maintenance_failed'}],
        play_vars={'app_config': config, '_cfg_backup_root': str(tmp_path / 'saved'),
                   '_cfg_backup_paths': [f['dest'] for f in config['files']],
                   'config_ready_retries': 1, 'config_ready_delay': 0},
        check=check)
    detail = re.search(r'DETAIL (.*?) END', ' '.join(out.split()))
    return {'rc': rc, 'out': out, 'detail': detail and detail[1],
            'live': {p.name: p.read_text() for p in folder.iterdir()},
            'calls': log.read_text().splitlines() if log.exists() else [], 'saved': (tmp_path / 'saved').exists()}


def test_every_config_is_tested_before_anything_restarts(tmp_path):
    done = run(tmp_path)
    assert done['rc'] == 0, done['out']
    assert done['live'] == NEW
    assert done['calls'] == ['test one', 'test two', 'restart one', 'ready one', 'reload two']
    assert done['detail'] == 'one.conf, two.conf, extra.conf changed, one, two running on it'
    assert '+new one' in done['out'] and '+new two' not in done['out']   # the changes are shown, a secret file's are not


def test_only_the_service_whose_file_changed_restarts(tmp_path):
    done = run(tmp_path, live=dict(NEW, **{'two.conf': 'old two\n'}))
    assert done['rc'] == 0, done['out']
    assert done['calls'] == ['test two', 'reload two']


def test_nothing_to_change(tmp_path):
    done = run(tmp_path, live=NEW)
    assert done['rc'] == 0, done['out']
    assert done['calls'] == [] and done['detail'] == 'nothing had to change'


def test_check_mode_writes_and_runs_nothing(tmp_path):
    done = run(tmp_path, check=True)
    assert done['rc'] == 0, done['out']
    assert done['live'] == OLD and done['calls'] == [] and not done['saved']
    assert done['detail'] == 'one.conf, two.conf, extra.conf would change'
    assert '+new one' in done['out']


@pytest.mark.parametrize('case, calls, said', [
    ({'broken_template': True}, [], 'not_defined_anywhere'),
    # refused: nothing was restarted, so nothing has to be
    ({'fails': ['test two!new']}, ['test one', 'test two', 'test one', 'test two'], 'two refuses the config: bad two |'),
    # accepted, but it does not come back: restarted again on the old file, and the second service is never touched
    ({'fails': ['ready one!new']},
     ['test one', 'test two', 'restart one', 'ready one', 'ready one', 'restart one', 'ready one', 'test one', 'test two'],
     'one did not come back: bad one |'),
    ({'fails': ['restart one!new']},
     ['test one', 'test two', 'restart one', 'restart one', 'ready one', 'test one', 'test two'],
     'one could not be restarted: bad one |'),
])
def test_a_failure_puts_everything_back(tmp_path, case, calls, said):
    done = run(tmp_path, **case)
    assert done['rc'] != 0 and 'finished as failed' in done['out'], done['out']
    assert done['live'] == OLD                       # changed files back, the added one gone
    assert done['calls'] == calls
    assert said in done['detail'] and done['detail'].endswith('| the previous files are back')


def test_an_undo_that_does_not_help_says_so(tmp_path):
    done = run(tmp_path, fails=['ready one'])
    assert done['rc'] != 0 and done['live'] == OLD
    assert done['detail'].endswith('| the previous files are back | STILL BROKEN: one did not come back: bad one')


def configs():
    for path in sorted((ROOT / 'vars/configs').glob('*.yaml')):
        data = yaml.safe_load(path.read_text())
        if isinstance(data, dict) and 'app_config' in data:
            yield path.stem, data['app_config']


def test_every_app_is_complete_and_named_in_the_header():
    header = re.search(r'^#   app=<name>\s+(.*)$', (ROOT / 'deploy_app_config.yaml').read_text(), re.M)[1]
    assert sorted(set(re.findall(r'\w+', header)) - {'or'}) == [app for app, _ in configs()]
    for app, config in configs():
        names = [service['name'] for service in config['services']]
        assert {f['service'] for f in config['files']} == set(names), app
        assert all({'test', 'apply'} <= set(service) for service in config['services']), app
        for service in config['services']:
            assert 'restart' not in service['apply'] or 'ready' in service, (app, service['name'])
        for file in config['files']:
            assert Path(ROOT / 'templates' / file['src']).is_file(), file['src']

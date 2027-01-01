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


def run(tmp_path, fails=(), broken_template=False, live=OLD, check=False, more=None, extra=None):
    env = Env(tmp_path)
    (env.dir / 'files').symlink_to(ROOT / 'files')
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
    # Reads what it is given: a stub that ends first can break the pipe of the caller
    stub = [f'#!/bin/sh\necho "$*" >> {log}\ncase "$*" in "exec -i "*) cat > /dev/null;; esac\n']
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
    for name in ('before', 'after', 'steps'):      # an app's own task files: each calls the stub with its name
        (tmp_path / f'{name}.yaml').write_text(yaml.safe_dump([{'ansible.builtin.command': f'docker {name} two',
                                                                'check_mode': False}]))
    config.update(more(tmp_path) if more else {})
    rc, out = env.run(
        [{'ansible.builtin.include_tasks': 'tasks/config/deploy.yaml'},
         {'ansible.builtin.debug': {'msg': 'DETAIL {{ _config_detail }} END'}},
         {'ansible.builtin.fail': {'msg': 'finished as failed'}, 'when': 'maintenance_failed'}],
        play_vars={'app_config': config, '_cfg_backup_root': str(tmp_path / 'saved'),
                   'config_ready_retries': 1, 'config_ready_delay': 0, **(extra or {})},
        check=check)
    detail = re.search(r'DETAIL (.*?) END', ' '.join(out.split()))
    return {'rc': rc, 'out': out, 'detail': detail and detail[1],
            'live': {p.name: p.read_text() if p.is_file() else None for p in folder.iterdir()},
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


def test_an_app_that_reads_its_files_itself_is_not_restarted(tmp_path):
    file = {'src': 'one.conf.j2', 'dest': str(tmp_path / 'live/one.conf'), 'mode': '0644'}
    done = run(tmp_path, more=lambda _: {'files': [file], 'services': []})
    assert done['rc'] == 0, done['out']
    assert done['live']['one.conf'] == NEW['one.conf'] and done['calls'] == []
    assert done['detail'] == 'one.conf changed'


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


def test_a_failed_undo_is_said_too(tmp_path):
    """The saved copy is gone when the restart fails, so nothing can be put back."""
    done = run(tmp_path, more=lambda folder: {'services': [
        {'name': 'one', 'apply': f'rm -rf {folder}/saved; false'}, {'name': 'two', 'apply': 'docker reload two'}]})
    assert done['rc'] != 0 and 'finished as failed' in done['out'], done['out']
    saved = f'{tmp_path}/saved'
    assert done['detail'].endswith(f'| THE UNDO FAILED TOO, put the files back by hand from {saved}: no saved config at {saved}')


def own_tasks(tmp_path):
    """An app with a folder it owns, its own steps instead of a restart, and a check before and after."""
    return {'before': str(tmp_path / 'before.yaml'), 'after': str(tmp_path / 'after.yaml'),
            'folders': [{'path': str(tmp_path / 'live/sub'), 'mode': '0755'}],
            'owned': [{'path': str(tmp_path / 'live'), 'pattern': '*.conf', 'keep': ['kept.conf'], 'service': 'two'}],
            'services': [{'name': 'one', 'test': 'docker test one', 'apply': 'docker restart one'},
                         {'name': 'two', 'steps': str(tmp_path / 'steps.yaml')}]}


OTHERS = {'hand.sample': 'not ours\n', 'kept.conf': 'left alone\n'}
CURRENT = dict(NEW, **OTHERS, **{'left.conf': 'old left\n'})


def files(done):
    return {name: text for name, text in done['live'].items() if text is not None}


def test_a_leftover_is_removed_and_its_service_told(tmp_path):
    done = run(tmp_path, live=CURRENT, more=own_tasks)
    assert done['rc'] == 0, done['out']
    assert files(done) == dict(NEW, **OTHERS) and (tmp_path / 'live/sub').is_dir()
    assert done['calls'] == ['before two', 'steps two', 'after two']
    assert done['detail'] == 'left.conf removed, two running on it'


def test_the_running_app_is_checked_even_when_nothing_changed(tmp_path):
    done = run(tmp_path, live=NEW, more=own_tasks)
    assert done['rc'] == 0, done['out']
    assert done['calls'] == ['before two', 'after two'] and done['detail'] == 'nothing had to change'


def test_check_mode_asks_only_whether_the_app_is_ready(tmp_path):
    done = run(tmp_path, live=CURRENT, more=own_tasks, check=True)
    assert done['rc'] == 0, done['out']
    assert files(done) == CURRENT and done['calls'] == ['before two']
    assert done['detail'] == 'left.conf would be removed'


@pytest.mark.parametrize('fails, live, calls, back', [
    (['before two'], CURRENT, ['before two'], False),                                       # nothing was touched
    (['steps two'], CURRENT, ['before two', 'steps two', 'steps two'], True),
    (['after two'], CURRENT, ['before two', 'steps two', 'after two', 'steps two'], True),
    (['after two'], NEW, ['before two', 'after two'], False),                               # nothing to undo
])
def test_a_failing_own_step(tmp_path, fails, live, calls, back):
    done = run(tmp_path, live=live, more=own_tasks, fails=fails)
    assert done['rc'] != 0 and 'finished as failed' in done['out'], done['out']
    assert files(done) == live and done['calls'] == calls
    assert ('the previous files are back' in done['detail']) == back


@pytest.mark.parametrize('fails', [[], ['before two'], ['after two']])
def test_the_clean_up_always_runs_last(tmp_path, fails):
    def more(folder):
        path = folder / 'cleanup.yaml'
        path.write_text(yaml.safe_dump([{'ansible.builtin.command': 'docker cleanup'}]))
        return dict(own_tasks(folder), cleanup=str(path))
    done = run(tmp_path, fails=fails, more=more)
    assert (done['rc'] == 0) == (not fails), done['out']
    assert done['calls'][-1] == 'cleanup' and done['calls'].count('cleanup') == 1


LOGINS = {'app_definitions': {'app': {'db_config': 'pg', 'db_names': ['app'], 'db_user': 'app', 'db_password': 'hidden-word'},
                              'other': {'db_config': 'pg', 'db_names': ['other'], 'db_user': 'other', 'db_password': 'x'}},
          'db_servers': {'pg': {'is_postgres': True, 'db_container_name': 'pg', 'db_username': 'admin', 'db_host': 'localhost'}}}


@pytest.mark.parametrize('check', [False, True])
def test_the_database_login_exists_before_the_files_name_it(tmp_path, check):
    done = run(tmp_path, more=lambda _: {'db_login': 'app'}, extra=LOGINS, check=check)
    assert done['rc'] == 0 and 'hidden-word' not in done['out'] + ' '.join(done['calls']), done['out']
    login = [n for n, call in enumerate(done['calls']) if 'login=app' in call]
    assert not any('other' in call for call in done['calls'])
    assert login == [] if check else len(login) == 1 and login[0] < done['calls'].index('test one')


def test_each_of_several_apps_gets_its_login(tmp_path):
    done = run(tmp_path, more=lambda _: {'db_login': ['app', 'other']}, extra=LOGINS)
    assert done['rc'] == 0, done['out']
    assert [sum(f'login={app}' in call for call in done['calls']) for app in ('app', 'other')] == [1, 1]


@pytest.mark.parametrize('if_there, container, rc, made', [(True, '', 0, False), (True, 'abc123', 0, True), (False, '', 0, True)])
def test_a_test_vm_without_the_database_server_makes_no_login(tmp_path, if_there, container, rc, made):
    """A rebuild of a machine whose apps have their databases on another one. Anywhere else a missing server is an error."""
    env, log = Env(tmp_path), tmp_path / 'calls'
    (env.dir / 'files').symlink_to(ROOT / 'files')
    docker = env.bin / 'docker'
    docker.write_text(f'#!/bin/sh\necho "$*" >> {log}\ncase "$*" in "ps "*) echo "{container}";; "exec -i "*) cat > /dev/null;; esac\n')
    docker.chmod(0o755)
    done, out = env.run([{'ansible.builtin.include_tasks': 'tasks/db/ensure_app_logins.yaml'}], play_vars={
        **LOGINS, '_login_on': 'localhost', '_login_if_there': if_there,
        '_login_dbs': [{'app': 'app', 'server': 'pg', 'user': 'app', 'database': 'app', 'parameters': '', 'readers': '',
                        'helper_of': ''}]})
    assert done == rc, out
    assert any('login=app' in call for call in log.read_text().splitlines()) is made


def test_without_its_database_login_no_file_changes(tmp_path):
    done = run(tmp_path, more=lambda _: {'db_login': 'app'}, extra=dict(LOGINS, db_servers={}))
    assert done['rc'] != 0 and done['live'] == OLD and done['calls'] == ['test one', 'test two'][:len(done['calls'])]


def test_one_file_can_restart_two_services(tmp_path):
    file = {'src': 'one.conf.j2', 'dest': str(tmp_path / 'live/one.conf'), 'mode': '0644', 'service': ['one', 'two']}
    done = run(tmp_path, more=lambda _: {'files': [file]})
    assert done['rc'] == 0, done['out']
    assert done['calls'] == ['test one', 'test two', 'restart one', 'ready one', 'reload two']


@pytest.mark.parametrize('fails', [[], ['after two']])
def test_assets_are_copied_and_undone_like_the_files(tmp_path, fails):
    source, target = tmp_path / 'assets', tmp_path / 'www'
    (source / 'fonts').mkdir(parents=True)
    (source / 'fonts/a.woff2').write_bytes(b'\xff{{ not jinja')
    target.mkdir()
    (target / 'page.html').write_text('old page\n')
    asset = {'name': 'page', 'src': f'{source}/', 'dest': str(target), 'owner': str(os.getuid()), 'group': str(os.getgid())}
    done = run(tmp_path, live=NEW, fails=fails, more=lambda p: dict(own_tasks(p), assets=[asset]))
    assert (done['rc'] == 0) == (not fails), done['out']
    assert (target / 'page.html').read_text() == 'old page\n'
    assert (target / 'fonts/a.woff2').exists() == (not fails)
    assert fails or done['detail'] == 'page changed'                # served as they are: nothing restarts
    assert done['calls'] == ['before two', 'after two']


@pytest.mark.parametrize('fails, live, calls', [
    ([], 'a\nlog main;\nlog ours old;\nlog stdout;\n', ['reload two']),
    (['reload two'], 'a\nlog main;\nlog ours old;\nlog stdout;\n', ['reload two', 'reload two']),    # put back
    ([], 'a\nlog main;\nlog ours new;\n', []),                                                       # nothing to do
])
def test_lines_in_a_file_of_the_app(tmp_path, fails, live, calls):
    theirs = tmp_path / 'nginx.conf'
    theirs.write_text(live)
    line = {'dest': str(theirs), 'service': 'two'}
    done = run(tmp_path, live=NEW, fails=fails, more=lambda _: {
        'services': [{'name': 'one', 'apply': 'docker reload one'}, {'name': 'two', 'apply': 'docker reload two'}],
        'lines': [dict(line, regexp='^log ours', line='log ours new;', insertafter='^log main'),
                  dict(line, regexp='^log stdout', state='absent')]})
    assert (done['rc'] == 0) == (not fails), done['out']
    assert theirs.read_text() == (live if fails else 'a\nlog main;\nlog ours new;\n')
    assert done['calls'] == calls
    assert fails or done['detail'] == ('nginx.conf changed, two running on it' if calls else 'nothing had to change')


@pytest.mark.parametrize('check', [False, True])
def test_a_file_with_a_secret_line_is_not_shown_at_all(tmp_path, check):
    theirs = tmp_path / 'config.xml'
    old = '<Config>\n  <Key>api-key</Key>\n  <User>admin</User>\n  <Word>old-word</Word>\n</Config>\n'
    theirs.write_text(old)
    line = {'dest': str(theirs), 'service': 'two'}
    done = run(tmp_path, live=NEW, check=check, more=lambda _: {'files': [], 'lines': [
        dict(line, name='App user', regexp=r'^\s*<User>', line='  <User>app</User>'),
        dict(line, name='App password', regexp=r'^\s*<Word>', line='  <Word>new-word</Word>', secret=True)]})
    assert done['rc'] == 0, done['out']
    assert not any(word in done['out'] for word in ('api-key', 'old-word', 'new-word'))     # also not next to the user's line
    if check:
        assert theirs.read_text() == old and done['detail'] == 'App user, App password would change'
        return
    assert theirs.read_text() == old.replace('admin', 'app').replace('old-word', 'new-word')
    assert done['calls'] == ['test two', 'reload two']
    assert done['detail'] == 'App user, App password changed, two running on it'


@pytest.mark.parametrize('state, ok', [('running healthy', True), ('exited unhealthy', False)])
def test_a_container_counts_as_back_when_it_is_healthy(tmp_path, state, ok):
    env = Env(tmp_path)
    docker = env.bin / 'docker'
    docker.write_text(f'#!/bin/sh\necho "$1 $2" >> {tmp_path}/calls\n[ "$1" = inspect ] && echo "{state}"\nexit 0\n')
    docker.chmod(0o755)
    rc, out = env.run([{'ansible.builtin.include_tasks': 'tasks/config/apply_service.yaml'}],
                      play_vars={'_config_applied': [], '_wait_seconds': 1, '_wait_poll': 1, '_config_service': {
                          'name': 'App', 'steps': 'tasks/config/restart_container.yaml', 'container': 'app'}})
    assert (rc == 0) == ok, out
    assert (tmp_path / 'calls').read_text().startswith('restart app\n')
    assert ok or 'App could not be restarted: app did not come back within 1 s' in ' '.join(out.split())


def configs():
    for path in sorted((ROOT / 'vars/configs').rglob('*.yaml')):
        data = yaml.safe_load(path.read_text())
        if isinstance(data, dict) and 'app_config' in data:
            assert path.parent.name == 'apps', path      # where deploy_app_config.yaml looks for it
            config = data['app_config']
            if isinstance(config['files'], str):      # an expression over lists in the same file: check what is written out
                config['files'] = [f for value in data.values() if isinstance(value, list)
                                   for f in value if isinstance(f, dict) and {'src', 'dest'} <= set(f)]
            yield path.stem, config


def test_every_app_is_complete_and_named_in_the_header():
    header = re.search(r'^#   app=<name> — (.*)$', (ROOT / 'deploy_app_config.yaml').read_text(), re.M)[1]
    apps = [app for app, _ in configs()]
    assert sorted(set(re.findall(r'\w+', header)) - {'or'}) == apps
    jobs = yaml.safe_load((ROOT / 'vars/configs/semaphore_templates.yaml').read_text())['semaphore_templates']
    offered = []
    for job in (job for job in jobs if job['playbook'] == 'deploy_app_config.yaml'):
        offered += ([choice['value'] for choice in job['survey'][0]['values']] if 'survey' in job
                    else re.findall(r'app=(\w+)', job['arguments']))        # a job of its own, for its schedule
    assert sorted(offered) == apps
    for app, config in configs():
        names = [service['name'] for service in config['services']]
        lines = config.get('lines', [])
        used = [f['service'] for f in config['files'] + (lines if isinstance(lines, list) else []) if 'service' in f]
        assert {name for s in used for name in (s if isinstance(s, list) else [s])} == set(names), app
        assert {o['service'] for o in config.get('owned', []) if 'service' in o} <= set(names), app
        for service in config['services']:
            if service['name'] != 'VNC server':      # systemd reads its one line; PiKVM tests the config they share
                assert {'test', 'apply'} <= set(service) or 'steps' in service, (app, service['name'])
            assert ('container' in service) == ('restart_container' in service.get('steps', '')), (app, service['name'])
            assert 'restart' not in service.get('apply', '') or 'ready' in service, (app, service['name'])
        own = [config.get('before'), config.get('after'), config.get('cleanup'), *(s.get('steps') for s in config['services'])]
        assert all((ROOT / name).is_file() for name in own if name), app
        for file in config['files']:
            assert Path(ROOT / 'templates' / file['src']).is_file(), file['src']

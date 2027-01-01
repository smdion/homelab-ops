"""roles/docker_stacks: a container that moves to another stack, and a stack the host no longer has. The real task files
run with ansible-playbook against localhost; `docker` is a stub that plays the containers of STATE and logs its calls."""

import json
from pathlib import Path

import pytest
import yaml

from test_backup_restore_tasks import Env, debug, pytestmark  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / 'roles' / 'docker_stacks' / 'tasks'
STUB = r'''#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
containers = json.loads(os.environ['STATE'])         # name: [project, working_dir]
volumes = json.loads(os.environ.get('VOLUMES', '{}'))   # name: [number of options, compose key, folder]
if argv[0] == 'inspect' and '.Mounts' in ' '.join(argv):
    print('\n'.join(v for v in volumes if not v.startswith('seerr_')))
elif argv[:2] == ['volume', 'inspect']:
    options, key, folder = volumes[argv[-1]]
    print(folder if argv[3] == '{{.Mountpoint}}' else '%s %s %s' % (options, key, folder))
elif argv[0] == 'inspect':
    if argv[-1] not in containers:
        sys.exit(1)
    print(' '.join(containers[argv[-1]]))
elif argv[0] == 'ps':
    if os.environ.get('PS_FAIL'):
        sys.exit(1)
    project = next(a for a in argv if a.startswith('label=')).split('=')[-1]
    print('\n'.join(n for n, c in containers.items() if c[0] == project))
elif argv[:3] == ['compose', 'config', '--images']:
    if os.environ.get('FAIL') == 'config':
        sys.exit(1)
    print('here:latest\nnew:latest\nhere:latest')
elif argv[:2] == ['image', 'inspect']:
    sys.exit(0 if argv[2] == 'here:latest' else 1)
else:
    with open(os.environ['DOCKER_LOG'], 'a') as f:
        f.write(json.dumps({'argv': argv}) + '\n')
    sys.exit(1 if argv[0] == os.environ.get('FAIL') else 0)
'''


@pytest.fixture
def host(tmp_path):
    env = Env(tmp_path)
    (env.bin / 'docker').write_text(STUB)
    (env.dir / 'stacks').mkdir()
    return env


def tasks(name):
    out = yaml.safe_load((ROLE / name).read_text())
    for task in out:
        if 'delay' in task:
            task['delay'] = 0
    return out


def run(host, steps, containers, play_vars=None, env=None):
    base = host.dir / 'stacks'
    state = {n: [p, w.replace('BASE', str(base))] for n, (p, w) in containers.items()}
    return host.run(steps, dict({'stacks_base_path': str(base)}, **(play_vars or {})),
                    env=dict({'STATE': json.dumps(state)}, **(env or {})))


def test_only_containers_of_another_stack_of_ours_move(host):
    stage = host.dir / 'stage'
    stage.mkdir()
    (stage / 'docker-compose.yaml.new').write_text(
        'services:\n' + ''.join('  %s:\n    container_name: %s\n' % (n, n)
                                for n in ('moved', '"quoted"', 'here', 'by-hand', 'elsewhere', 'new')))
    rc, out = run(host, tasks('find_moved.yaml') + [debug('moved={{ _docker_stacks_moved | to_json }}')], {
        'moved': ['media', 'BASE/media'],
        'quoted': ['apps', 'BASE/apps'],
        'here': ['seerr', 'BASE/seerr'],
        'by-hand': ['', ''],                         # docker run: no labels
        'elsewhere': ['media', '/home/me/media'],    # a compose project that is not ours
    }, {'_current_stack': 'seerr', '_docker_stacks_stage_dir': str(stage)})
    assert rc == 0, out
    expected = [{'name': 'moved', 'from': 'media'}, {'name': 'quoted', 'from': 'apps'}]
    assert 'moved=' + json.dumps(expected) in out.replace('\\"', '"'), out


def test_a_stack_without_moves(host):
    stage = host.dir / 'stage'
    stage.mkdir()
    (stage / 'docker-compose.yaml.new').write_text('services:\n  here:\n    container_name: here\n')
    rc, out = run(host, tasks('find_moved.yaml') + [debug('moved={{ _docker_stacks_moved | length }}')],
                  {'here': ['seerr', 'BASE/seerr']}, {'_current_stack': 'seerr', '_docker_stacks_stage_dir': str(stage)})
    assert rc == 0 and 'moved=0' in out, out


MOVE = {'_current_stack': 'seerr', '_docker_stacks_moved': [{'name': 'a', 'from': 'media'}, {'name': 'b', 'from': 'media'}]}


def test_only_a_missing_image_is_pulled_and_before_anything_stops(host):
    # An image that is there stays as it is, also with the tag "latest": a move is no update.
    rc, out = run(host, tasks('take_over.yaml'), {}, dict(MOVE, _docker_stacks_dir=str(host.dir)))
    assert rc == 0, out
    assert [c['argv'] for c in host.docker_calls()] == [
        ['pull', '--quiet', 'new:latest'], ['stop', 'a', 'b'], ['rm', 'a', 'b']]


@pytest.mark.parametrize('fail,last', [('config', []), ('pull', ['pull']), ('stop', ['stop'])])
def test_a_failed_step_ends_it(host, fail, last):
    rc, out = run(host, tasks('take_over.yaml'), {}, dict(MOVE, _docker_stacks_dir=str(host.dir)), {'FAIL': fail})
    assert rc != 0, out
    assert [c['argv'][0] for c in host.docker_calls()][-1:] == last         # nothing was removed


def volumes(host):
    """The volumes of the containers that move: one with data, a bind mount, one compose did not make. And the new one."""
    folders = {n: host.dir / 'volumes' / n for n in ('media_app_data', 'media_core', 'by_hand', 'seerr_app_data')}
    for folder in folders.values():
        folder.mkdir(parents=True)
        (folder / folder.name).write_text('x')
    keys = {'media_app_data': [0, 'app_data'], 'media_core': [3, 'core'], 'by_hand': [0, ''], 'seerr_app_data': [0, 'app_data']}
    return folders, {'VOLUMES': json.dumps({n: [*keys[n], str(folders[n])] for n in keys})}


def test_the_data_in_a_named_volume_moves_along(host):
    folders, env = volumes(host)
    rc, out = run(host, tasks('take_over.yaml'), {}, dict(MOVE, _docker_stacks_dir=str(host.dir)), env)
    assert rc == 0, out
    calls = [c['argv'] for c in host.docker_calls()][1:]
    assert [c[:2] for c in calls] == [['stop', 'a'], ['volume', 'create'], ['rm', 'a']]      # one volume, while stopped
    assert calls[1][2:] == ['--label', 'com.docker.compose.project=seerr', '--label', 'com.docker.compose.volume=app_data',
                            'seerr_app_data']
    assert {p.name for p in folders['seerr_app_data'].iterdir()} == {'media_app_data', 'seerr_app_data'}
    assert (folders['media_app_data'] / 'media_app_data').exists()                          # the old one stays


def test_a_failed_copy_starts_the_old_containers_again(host):
    folders, env = volumes(host)
    (folders['media_app_data'] / 'media_app_data').unlink()
    folders['media_app_data'].rmdir()
    rc, out = run(host, tasks('take_over.yaml'), {}, dict(MOVE, _docker_stacks_dir=str(host.dir)), env)
    assert rc != 0 and 'run in their old stack again' in out, out
    assert [c['argv'][0] for c in host.docker_calls()][-1] == 'start'                       # and nothing was removed


def stack_dir(host, name, first='x-base: &base', extra=()):
    folder = host.dir / 'stacks' / name
    folder.mkdir()
    (folder / 'docker-compose.yaml').write_text(first + '\n')
    for f in ('.env', '.rollback_snapshot.json', *extra):
        (folder / f).write_text('x')
    return folder


def retire(host, containers, **kwargs):
    return run(host, tasks('retire_stacks.yaml') + [debug('report={{ docker_stacks_deploy_report | default([]) | to_json }}')],
               containers, {'host_stacks': ['infra', 'seerr']}, **kwargs)


def test_an_old_stack_goes_when_it_is_empty(host):
    kept = {n: stack_dir(host, n) for n in ('infra', 'busy')}
    gone = stack_dir(host, 'media')
    foreign = stack_dir(host, 'mine', first='services:')      # not written by this role
    noted = stack_dir(host, 'old', extra=['notes.txt'])
    rc, out = retire(host, {'x': ['busy', 'BASE/busy'], 'y': ['busy', 'BASE/busy'], 'z': ['infra', 'BASE/infra']})
    assert rc == 0, out
    assert not gone.exists()
    assert [sorted(p.name for p in d.iterdir()) for d in (*kept.values(), foreign)] == \
        [['.env', '.rollback_snapshot.json', 'docker-compose.yaml']] * 3
    assert [p.name for p in noted.iterdir()] == ['notes.txt']
    text = out.replace('\\"', '"')
    assert '{"stack": "busy", "changes": ["kept: it still has x y"]}' in text
    assert '{"stack": "media", "changes": ["removed: no longer a stack of this host"]}' in text
    assert 'its folder still holds notes.txt' in text
    assert '"stack": "mine"' not in text and '"stack": "infra"' not in text


def test_nothing_is_cleared_when_docker_does_not_answer(host):
    folder = stack_dir(host, 'media')
    rc, out = retire(host, {}, env={'PS_FAIL': '1'})
    assert rc != 0, out
    assert (folder / '.env').exists()


@pytest.mark.parametrize('deployed,cleared', [(['infra', 'seerr'], True), (['seerr'], False)])
def test_only_a_run_over_all_stacks_clears(host, deployed, cleared):
    task = next(t for t in yaml.safe_load((ROLE / 'main.yaml').read_text()) if t['name'].startswith('Clear stacks'))
    rc, out = run(host, [dict(debug('would clear'), when=task['when'])], {},
                  {'host_stacks': ['infra', 'seerr'], 'docker_stacks_list': deployed, 'docker_stacks_stage_only': False})
    assert rc == 0, out
    assert ('would clear' in out) is cleared


def test_the_move_comes_right_before_the_start():
    names = [t.get('name', '') for t in yaml.safe_load((ROLE / 'deploy_one.yaml').read_text())]
    start = next(i for i, n in enumerate(names) if n.startswith('Start stack'))
    assert names[start - 1].startswith('Take over containers')
    main = [t['name'] for t in yaml.safe_load((ROLE / 'main.yaml').read_text())]
    assert main.index('Clear stacks this host no longer has') == main.index('Deploy each assigned stack') + 1

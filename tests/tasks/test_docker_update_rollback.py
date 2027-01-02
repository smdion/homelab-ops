"""Plan B5: Docker update holds and rollback by digest, under a stub `docker` (tests/tasks/update_stubs/docker.py).

files/docker/update_stack.sh and files/docker/update_unraid.sh run as they do on a host, with the stub first on PATH and the
helpers dir pointed at a scratch dir (the real pull_with_retry.sh, a get_push_epoch.sh that reads the stub state).
tasks/docker/rollback_images.yaml runs through ansible-playbook against localhost (become off).

  - LR-S13: a service held by update_delay_days gets its tag put back on the image it runs; recreates use
    --no-deps; an unknown push age holds.
  - LR-S14: a pruned image rolls back by its recorded digest, never by the tag; no digest fails (rc != 0).
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import playbook_task

ROOT = Path(__file__).resolve().parents[2]
STUBS = Path(__file__).resolve().parent / 'update_stubs'
OLD, NEW = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
DB_OLD, DB_NEW = 'sha256:' + 'c' * 64, 'sha256:' + 'd' * 64
DIGEST = 'example/web@sha256:' + '1' * 64


def _tool(name):
    local = Path(sys.executable).parent / name
    return str(local) if local.exists() else shutil.which(name)


PLAYBOOK_BIN = _tool('ansible-playbook')
DAY = 86400


class Host:
    def __init__(self, tmp_path, state):
        self.tmp = tmp_path
        self.bin = tmp_path / 'bin'
        self.bin.mkdir()
        for stub, name in (('docker.py', 'docker'), ('update_container.py', 'update_container')):
            target = self.bin / name
            target.write_text('#!%s\n%s' % (sys.executable, (STUBS / stub).read_text()))
            target.chmod(0o755)
        self.helpers = tmp_path / 'helpers'
        self.helpers.mkdir()
        for name in ('pull_with_retry.sh', 'update_common.sh'):
            shutil.copy(ROOT / 'files' / 'docker' / name, self.helpers / name)
        (self.helpers / 'get_push_epoch.sh').write_text(
            'get_push_epoch() {\n'
            '  "%s" -c \'import json,os,sys; s=json.load(open(os.environ["DOCKER_STATE"])); '
            'print(s.get("push_epoch", {}).get(sys.argv[1], 0))\' "$1"\n'
            '}\n' % sys.executable)
        self.state_file = tmp_path / 'state.json'
        self.state_file.write_text(json.dumps(state))
        self.stack_dir = tmp_path / 'stack'
        self.stack_dir.mkdir()
        self.env = dict(os.environ, PATH='%s:%s' % (self.bin, os.environ.get('PATH', '')),
                        DOCKER_STATE=str(self.state_file), UPDATE_HELPER_DIR=str(self.helpers),
                        UPDATE_CONTAINER_CMD=str(self.bin / 'update_container'))

    @property
    def state(self):
        return json.loads(self.state_file.read_text())

    def run(self, script, *args):
        r = subprocess.run(['/bin/bash', str(ROOT / 'files' / 'docker' / script)] + [str(a) for a in args],
                           cwd=self.stack_dir, env=self.env, capture_output=True, text=True, timeout=60)
        return r, (json.loads(r.stdout) if r.stdout.strip().startswith('[') else None)


def stack_state(web_push_age_days=None, db_push_age_days=30):
    """web and db, both with a newer image in the registry; push ages in days (None = unknown)."""
    now = int(time.time())
    push = {}
    if web_push_age_days is not None:
        push['example/web:latest'] = now - web_push_age_days * DAY
    if db_push_age_days is not None:
        push['example/db:16'] = now - db_push_age_days * DAY
    return {
        'images': {OLD: {'repo_digests': [DIGEST]}, DB_OLD: {'repo_digests': ['example/db@sha256:' + '2' * 64]}},
        'tags': {'example/web:latest': OLD, 'example/db:16': DB_OLD},
        'registry': {'example/web:latest': NEW, 'example/db:16': DB_NEW},
        'containers': {
            'c1': {'name': 'stack-web-1', 'service': 'web', 'image': 'example/web:latest', 'image_id': OLD},
            'c2': {'name': 'stack-db-1', 'service': 'db', 'image': 'example/db:16', 'image_id': DB_OLD},
        },
        'push_epoch': push,
    }


def by_name(results):
    return {r['name']: r for r in results}


# ── update_stack.sh (LR-S13) ────────────────────────────────────────────────────────────────────────────────────────

def test_stack_held_service_is_tagged_back_and_only_approved_recreated(tmp_path):
    h = Host(tmp_path, stack_state(web_push_age_days=1, db_push_age_days=30))
    r, res = h.run('update_stack.sh', 3, 'web', 'db')
    assert r.returncode == 0, r.stderr
    res = by_name(res)
    assert res['web']['held'] is True and res['web']['hold_reason'] == 'too_new'
    assert res['web']['updated'] is False
    assert res['db']['held'] is False and res['db']['updated'] is True
    s = h.state
    assert s['tags']['example/web:latest'] == OLD, 'the held tag must point back at the running image'
    assert s['containers']['c1']['image_id'] == OLD
    assert s['containers']['c2']['image_id'] == DB_NEW
    ups = [c for c in s['calls'] if c[:2] == ['compose', 'up']]
    assert ups == [['compose', 'up', '-d', '--no-deps', 'db']]
    tag_calls = [c for c in s['calls'] if c[0] == 'tag']
    assert tag_calls == [['tag', OLD, 'example/web:latest']]
    assert s['calls'].index(tag_calls[0]) < s['calls'].index(ups[0]), 're-tag must happen before the recreate'


def test_stack_unknown_push_age_holds(tmp_path):
    h = Host(tmp_path, stack_state(web_push_age_days=None, db_push_age_days=30))
    r, res = h.run('update_stack.sh', 3, 'web', 'db')
    assert r.returncode == 0, r.stderr
    res = by_name(res)
    assert res['web']['held'] is True and res['web']['hold_reason'] == 'push_age_unknown'
    assert h.state['tags']['example/web:latest'] == OLD
    assert h.state['containers']['c1']['image_id'] == OLD


def test_stack_no_delay_updates_everything(tmp_path):
    h = Host(tmp_path, stack_state(web_push_age_days=1))
    r, res = h.run('update_stack.sh', 0, 'web', 'db')
    assert r.returncode == 0, r.stderr
    assert all(x['updated'] and not x['held'] for x in res)
    assert {x['name']: (x['old_tag'], x['tag']) for x in res} == {'web': ('latest', 'latest'), 'db': ('16', '16')}
    assert [c for c in h.state['calls'] if c[:2] == ['compose', 'up']] == [['compose', 'up', '-d', '--no-deps', 'web', 'db']]


def test_stack_up_failure_exits_3_with_valid_results(tmp_path):
    st = stack_state(web_push_age_days=30)
    st['up_fail'] = True
    h = Host(tmp_path, st)
    r, res = h.run('update_stack.sh', 3, 'web', 'db')
    assert r.returncode == 3
    assert all(x['up_failed'] for x in res)


# ── update_unraid.sh (LR-S13 on docker_run hosts) ───────────────────────────────────────────────────────────────────

def unraid_state(web_push_age_days):
    st = stack_state(web_push_age_days=web_push_age_days, db_push_age_days=30)
    for c in st['containers'].values():
        c.pop('service')
    st['containers']['c1']['name'], st['containers']['c2']['name'] = 'web', 'db'
    return st


def test_unraid_held_image_tagged_back_approved_updated(tmp_path):
    h = Host(tmp_path, unraid_state(web_push_age_days=1))
    r, res = h.run('update_unraid.sh', 3, 'web', 'db')
    assert r.returncode == 0, r.stderr
    res = by_name(res)
    assert res['web']['held'] is True and res['web']['hold_reason'] == 'too_new' and res['web']['updated'] is False
    assert res['db']['updated'] is True
    assert (res['db']['old_tag'], res['db']['tag']) == ('16', '16')
    s = h.state
    assert s['tags']['example/web:latest'] == OLD
    assert [c for c in s['calls'] if c[0] == 'update_container'] == [['update_container', 'db']]


def test_unraid_unknown_push_age_holds(tmp_path):
    h = Host(tmp_path, unraid_state(web_push_age_days=None))
    _, res = h.run('update_unraid.sh', 3, 'web', 'db')
    assert by_name(res)['web']['hold_reason'] == 'push_age_unknown'
    assert h.state['tags']['example/web:latest'] == OLD


@pytest.mark.parametrize('broken,state', [('keeps_old', 'running'), ('stopped', 'exited'), ('gone', 'gone')])
def test_unraid_container_that_was_not_recreated_is_a_failure(tmp_path, broken, state):
    """update_container ends as a success whatever happened (2026-12-31)."""
    h = Host(tmp_path, dict(unraid_state(web_push_age_days=30), update_breaks={'web': broken}))
    r, res = h.run('update_unraid.sh', 0, 'web', 'db')
    assert r.returncode == 3 and 'web was not recreated' in r.stderr
    res = by_name(res)
    assert (res['web']['up_failed'], res['web']['state']) == (True, state)
    assert res['web']['updated'] is (broken == 'stopped')
    assert res['db']['updated'] and not res['db']['up_failed'], 'the next one is still updated'


@pytest.mark.parametrize('script,state', [('update_unraid.sh', unraid_state), ('update_stack.sh', stack_state)])
def test_both_scripts_report_the_same_fields(tmp_path, script, state):
    _, res = Host(tmp_path, state(web_push_age_days=1)).run(script, 3, 'web', 'db')
    assert [(r['name'], r['old_id'], r['new_id'], r['updated'], r['held'], r['state']) for r in res] == [
        ('web', 'a' * 12, 'a' * 12, False, True, 'running'), ('db', 'c' * 12, 'd' * 12, True, False, 'running')]
    assert all(set(r) == {'name', 'image', 'old_id', 'new_id', 'old_tag', 'tag', 'updated', 'pull_failed', 'pull_error',
                          'up_failed', 'held', 'hold_reason', 'state', 'held_tag'} for r in res)


@pytest.mark.parametrize('script,state', [('update_unraid.sh', unraid_state), ('update_stack.sh', stack_state)])
def test_a_held_image_says_which_version_waits(tmp_path, script, state):
    st = state(web_push_age_days=1)
    st['images'][NEW] = {'repo_digests': [], 'version': '3.17.0'}
    _, res = Host(tmp_path, st).run(script, 3, 'web', 'db')
    assert [(r['name'], r['held_tag']) for r in res] == [('web', '3.17.0'), ('db', '')]


# ── tasks/update/report_docker.yaml: what the alert and the log say ─────────────────────────────────────────────────

def _result(name, **over):
    return {'name': name, 'old_tag': '3.16.0', 'tag': '3.16.0', 'new_id': 'a', 'updated': False, 'pull_failed': False,
            'held': False, 'hold_reason': '', 'held_tag': '', **over}


HELD = _result('airtrail', held=True, hold_reason='too_new', held_tag='3.17.0')
WAITS = 'airtrail: 3.17.0 waits, 3.16.0 stays: it is less than 3 days old'


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
@pytest.mark.parametrize('results, chosen, status, fields', [
    ([HELD, _result('db')], {'stack': 'airtrail'}, 'nothing installed', ['⏳ Not installed yet']),
    ([HELD], {'unraid_container': 'airtrail'}, 'nothing installed', ['⏳ Not installed yet']),
    ([HELD, _result('db', updated=True, tag='17')], {'stack': 'airtrail'}, 'successful', ['✅ Updated', '⏳ Not installed yet']),
    ([HELD], {}, None, []),                                                  # the weekly run: nothing happened, no alert
    ([HELD, _result('db', updated=True, tag='17')], {}, 'successful', ['✅ Updated', '⏳ Not installed yet']),
    ([_result('db')], {'stack': 'airtrail'}, None, []),
])
def test_a_held_image_is_never_reported_as_installed(tmp_path, results, chosen, status, fields):
    """A run for AirTrail held 3.17.0 and ended green without a word (run 32975, 2027-01-02)."""
    for folder in ('tasks/update', 'tasks/common', 'tasks/docker'):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / 'filter_plugins').symlink_to(ROOT / 'filter_plugins')
    shutil.copy(ROOT / 'tasks/update/report_docker.yaml', tmp_path / 'tasks/update')
    alert = tmp_path / 'alert.json'
    sent = {k: '{{ discord_%s }}' % k for k in ('status', 'detail', 'color', 'fields')}
    (tmp_path / 'tasks/common/notify.yaml').write_text(json.dumps([
        {'ansible.builtin.copy': {'dest': str(alert), 'content': '{{ %s | to_json }}' % (
            '{' + ', '.join("'%s': discord_%s" % (k, k) for k in sent) + '}')}}]))
    for other in ('common/log_mariadb', 'common/clear_attention', 'docker/clear_image_updates'):
        (tmp_path / 'tasks' / (other + '.yaml')).write_text('[]')
    (tmp_path / 'pb.yaml').write_text(json.dumps([{'hosts': 'localhost', 'gather_facts': False, 'vars': {
        'update_failed': False, 'update_name': 'Docker', 'update_delay_days': 3, 'docker_update_results': results,
        'discord_color_failure': 1, 'discord_color_success': 2, 'discord_color_warning': 3, **chosen},
        'tasks': [{'ansible.builtin.include_tasks': 'tasks/update/report_docker.yaml'}]}]))
    env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
    r = subprocess.run([PLAYBOOK_BIN, '-i', 'localhost,', '-c', 'local', 'pb.yaml'], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert ('NOT INSTALLED YET' in r.stdout and WAITS in r.stdout) is (HELD in results), r.stdout
    got = json.loads(alert.read_text()) if alert.exists() else {'status': None, 'fields': []}
    assert got['status'] == status and [f['name'] for f in got['fields']] == fields
    if fields:
        assert got['fields'][-1]['value'] == '• ' + WAITS
        assert ('installs it at once' in got['detail']) is (got['color'] in (3, '3')) is (status == 'nothing installed')


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
@pytest.mark.parametrize('extra, ok', [
    ({}, True),
    ({'update_delay_days': '0', 'stack': 'airtrail'}, True),
    ({'update_delay_days': '0', 'unraid_container': 'plex'}, True),
    ({'update_delay_days': '7'}, True),
    ({'update_delay_days': '0'}, False),                                     # everything at once
    ({'update_delay_days': '', 'stack': 'airtrail'}, False),                 # a cleared form field
])
def test_the_wait_is_only_skipped_for_what_was_chosen(tmp_path, extra, ok):
    play = yaml.safe_load((ROOT / 'update_systems.yaml').read_text())[0]
    play['tasks'] = [t for t in play['tasks'] if t['name'] == 'Refuse to install the newest images of everything at once']
    assert len(play['tasks']) == 1
    (tmp_path / 'group_vars/all').mkdir(parents=True)
    (tmp_path / 'group_vars/all/main.yaml').symlink_to(ROOT / 'group_vars/all/00_main.yaml')      # it defines the wait as well
    (tmp_path / 'filter_plugins').symlink_to(ROOT / 'filter_plugins')
    (tmp_path / 'pb.yaml').write_text(json.dumps([play]))
    env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
    r = subprocess.run([PLAYBOOK_BIN, '-i', 'localhost,', '-c', 'local', 'pb.yaml', '-e',
                        json.dumps({'hosts_variable': 'all', 'config_file': 'docker', **extra})],
                       cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert (r.returncode == 0) is ok and (ok or 'Nothing was changed: update_delay_days' in r.stdout), r.stdout + r.stderr


# ── tasks/update/docker_results.yaml: the same judgement for both ───────────────────────────────────────────────────

def _one(name, up_failed=False, state='running'):
    return {'name': name, 'up_failed': up_failed, 'state': state}


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
@pytest.mark.parametrize('runs,kept,says', [
    ([{'rc': 0, 'stdout': json.dumps([_one('web')]), 'item': 'site'}, {'skipped': True, 'item': 'none'}], 'web', None),
    ([{'rc': 3, 'stdout': json.dumps([_one('web', True, 'exited'), _one('db')]), 'item': 'site'}], 'web,db',
     'stack site: web (exited).'),
    ([{'rc': 3, 'stdout': json.dumps([_one('plex', True, 'gone')])}], 'plex', 'image: plex (gone).'),
    ([{'rc': 3, 'stdout': '[]', 'item': 'site'}], '', 'stack site: a service without a container.'),
    ([{'skipped': True}], '', None),
])
def test_results_are_kept_before_a_failure_is_judged(tmp_path, runs, kept, says):
    (tmp_path / 'tasks').symlink_to(ROOT / 'tasks')
    (tmp_path / 'pb.yaml').write_text(json.dumps([{'hosts': 'localhost', 'gather_facts': False, 'tasks': [{
        'block': [{'ansible.builtin.include_tasks': 'tasks/update/docker_results.yaml', 'vars': {'_update_runs': runs}}],
        'always': [{'ansible.builtin.debug': {'msg': "KEPT:{{ docker_update_results | map(attribute='name') | join(',') }}."}}]}]}]))
    env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
    r = subprocess.run([PLAYBOOK_BIN, '-i', 'localhost,', '-c', 'local', 'pb.yaml'], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=120)
    assert 'KEPT:%s.' % kept in r.stdout and (r.returncode == 0) is (says is None), r.stdout + r.stderr
    assert says is None or says in r.stdout, r.stdout


# ── a failed pull says why ──────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('script,state', [('update_unraid.sh', unraid_state), ('update_stack.sh', stack_state)])
def test_a_failed_pull_carries_dockers_reason(tmp_path, script, state):
    st = state(web_push_age_days=30)
    st['images'][OLD]['repo_digests'] = [DIGEST]          # from a registry, so not "local only"
    st['pull_fail'] = ['example/web:latest']
    r, res = Host(tmp_path, st).run(script, 0, 'web', 'db')
    assert r.returncode == 0, r.stderr
    res = by_name(res)
    assert res['web']['pull_failed'] and not res['web']['updated']
    assert res['web']['pull_error'] == 'Error response from daemon: manifest unknown: example/web:latest'
    assert res['db']['pull_error'] == '' and res['db']['updated']


@pytest.mark.parametrize('body,reason', [
    ('printf \'Pulling\\nError: Get "https://x/v2/": bad \\\\ gateway\\n\\n\'; exit 1', "Error: Get 'https://x/v2/': bad / gateway"),
    ('exit 124', 'timed out after 300 seconds'),
    ('exit 1', 'exit code 1'),
    ('head -c 900 /dev/zero | tr "\\\\0" x; exit 1', 'x' * 200),
])
def test_the_reason_is_one_short_line_that_fits_in_json(tmp_path, body, reason):
    for name, text in (('docker', body), ('sleep', 'exit 0')):
        (tmp_path / name).write_text('#!/bin/sh\n%s\n' % text)
        (tmp_path / name).chmod(0o755)
    env = dict(os.environ, PATH='%s:%s' % (tmp_path, os.environ['PATH']))
    r = subprocess.run(['/bin/bash', '-c', '. "%s"; pull_with_retry x run || printf \'{"e":"%%s"}\' "$pull_error"'
                        % (ROOT / 'files/docker/pull_with_retry.sh')], env=env, capture_output=True, text=True, timeout=30)
    assert json.loads(r.stdout) == {'e': reason}, r.stderr


# ── rollback_images.yaml (LR-S14) ───────────────────────────────────────────────────────────────────────────────────

def run_rollback(tmp_path, snapshot_entry, state):
    h = Host(tmp_path, state)
    play = tmp_path / 'play'
    play.mkdir()
    (play / 'tasks').symlink_to(ROOT / 'tasks')
    (play / 'pb.yaml').write_text(json.dumps([{
        'hosts': 'localhost', 'gather_facts': False,
        'vars': {'_rollback_targets': ['web'], 'rollback_snapshot': {'containers': {'web': snapshot_entry}}},
        'tasks': [{'ansible.builtin.include_tasks': 'tasks/docker/rollback_images.yaml'}],
    }]))
    env = dict(h.env, ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
               ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false')
    env.pop('ANSIBLE_CONFIG', None)
    r = subprocess.run([PLAYBOOK_BIN, '-i', 'localhost,', '-c', 'local', 'pb.yaml',
                        '-e', 'ansible_become=false', '-e', 'ansible_python_interpreter=%s' % sys.executable],
                       cwd=play, env=env, capture_output=True, text=True, timeout=300)
    return r, h


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
def test_rollback_pruned_image_pulls_by_digest(tmp_path):
    st = stack_state()
    st['images'].pop(OLD)                      # the old image was pruned
    st['images'][NEW] = {'repo_digests': []}
    st['tags']['example/web:latest'] = NEW     # the tag names the new (broken) image
    st['registry'][DIGEST] = OLD               # the registry still has the old image by digest
    entry = {'image': 'example/web:latest', 'image_id': OLD, 'repo_digest': DIGEST, 'version': '1.0'}
    r, h = run_rollback(tmp_path, entry, st)
    assert r.returncode == 0, r.stdout + r.stderr
    s = h.state
    assert ['pull', DIGEST] in s['calls']
    assert ['pull', 'example/web:latest'] not in s['calls'], 'never pull the tag: it is the broken version'
    assert s['tags']['example/web:latest'] == OLD


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
def test_rollback_pruned_image_without_digest_fails(tmp_path):
    st = stack_state()
    st['images'].pop(OLD)
    st['images'][NEW] = {'repo_digests': []}
    st['tags']['example/web:latest'] = NEW
    entry = {'image': 'example/web:latest', 'image_id': OLD, 'version': '1.0'}   # a snapshot from before B5
    r, h = run_rollback(tmp_path, entry, st)
    assert r.returncode != 0
    assert 'no registry' in r.stdout and 'digest' in r.stdout
    assert not [c for c in h.state['calls'] if c[0] == 'pull'], 'nothing may be pulled'
    assert h.state['tags']['example/web:latest'] == NEW


def run_tasks(host, tasks, **play_vars):
    (host.tmp / 'pb.yaml').write_text(json.dumps([{'hosts': 'localhost', 'gather_facts': False,
                                                   'vars': {'stacks_base_path': str(host.tmp), **play_vars}, 'tasks': tasks}]))
    env = dict(host.env, ANSIBLE_NOCOLOR='1')
    env.pop('ANSIBLE_CONFIG', None)
    r = subprocess.run([PLAYBOOK_BIN, '-i', 'localhost,', '-c', 'local', 'pb.yaml', '-e', 'ansible_become=false',
                        '-e', 'ansible_python_interpreter=%s' % sys.executable],
                       cwd=host.tmp, env=env, capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout + r.stderr


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
@pytest.mark.parametrize('runs_now, had_one, kept', [
    (OLD, True, 'older'),      # nothing new this week: the saved version from before the last update stays
    (NEW, True, 'new'),
    (OLD, False, 'new'),       # the first run on a machine
])
def test_an_update_without_changes_keeps_the_older_saved_versions(tmp_path, runs_now, had_one, kept):
    """A rollback a week after a bad update "went back" to the bad version: the next weekly run had saved that one."""
    st = stack_state()
    st['containers']['c1']['image_id'] = runs_now
    h = Host(tmp_path, st)
    saved = {'timestamp': 'new', 'containers': {'web': {'image_id': OLD}, 'db': {'image_id': DB_OLD}}}
    (h.stack_dir / '.rollback_snapshot.new.json').write_text(json.dumps(saved))
    if had_one:
        (h.stack_dir / '.rollback_snapshot.json').write_text('{"timestamp": "older"}')
    rc, out = run_tasks(h, [playbook_task('tasks/update/docker_stacks.yaml', 'Keep the saved versions of the stacks that changed')],
                        _docker_snapshot_stacks={'results': [{'item': 'stack', 'stdout': json.dumps(saved)}]})
    assert rc == 0, out
    assert json.loads((h.stack_dir / '.rollback_snapshot.json').read_text())['timestamp'] == kept
    assert not (h.stack_dir / '.rollback_snapshot.new.json').exists()


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
@pytest.mark.parametrize('runs_now, ok', [(OLD, False), (NEW, True)])
def test_a_rollback_to_what_runs_already_is_refused(tmp_path, runs_now, ok):
    st = stack_state()
    st['containers']['c1']['image_id'] = runs_now
    rc, out = run_tasks(Host(tmp_path, st),
                        [playbook_task('rollback_docker.yaml', name) for name in (
                            'Look which image each of them runs now', 'Refuse a rollback to what runs already')],
                        _rollback_targets=['web'], _service_stack_map={'web': 'stack'},
                        rollback_snapshot={'timestamp': '2027-01-01', 'containers': {'web': {'image_id': OLD}}})
    assert (rc == 0) is ok, out
    assert ok or 'web already runs the version saved on 2027-01-01' in ' '.join(out.split()), out


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
def test_rollback_local_image_retags_fast(tmp_path):
    st = stack_state()
    st['images'][NEW] = {'repo_digests': []}
    st['tags']['example/web:latest'] = NEW
    entry = {'image': 'example/web:latest', 'image_id': OLD, 'repo_digest': DIGEST, 'version': '1.0'}
    r, h = run_rollback(tmp_path, entry, st)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not [c for c in h.state['calls'] if c[0] == 'pull']
    assert h.state['tags']['example/web:latest'] == OLD

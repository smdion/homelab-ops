"""restore_app.yaml when a host stops answering: Ansible drops it from the run at once, so Play 3 has to report it.

Plays 2 and 3 run as they are. Only the restore itself, the alert and the log row are replaced: the restore by one that
sets the facts of how far it came and then loses its host, the other two by a line in a file.
"""
import json
import subprocess

import pytest
import yaml
from test_backup_restore_tasks import PLAYBOOK_BIN, ROOT, Env

pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
RUN = {'run': '2027-01-03_010000', 'files': {'appdata': {'stack': {'file': 'files.tar.gz'}}, 'database': {}}}
LOSE = {'name': 'Lose the host', 'ansible.builtin.ping': None, 'vars': {'ansible_connection': 'ssh', 'ansible_port': 1}}


def line(sink, *names):
    given = '{{ {%s} | to_json }}' % ', '.join("'%s': %s" % (n, n) for n in names)
    return [{'name': 'Note it', 'delegate_to': 'localhost',
             'ansible.builtin.lineinfile': {'path': str(sink), 'line': given, 'create': True}}]


def lost(tmp_path, facts, lose=True):
    """(alerts, log rows, output) of a restore that came as far as `facts`"""
    env = Env(tmp_path)
    env.inventory.write_text(env.inventory.read_text() + 'apps1 ansible_connection=local ansible_host=127.0.0.1 '
                             'ansible_python_interpreter="{{ ansible_playbook_python }}"\n')
    plays = yaml.safe_load((ROOT / 'restore_app.yaml').read_text())[1:3]
    look = next(t for t in plays[1]['tasks'][0]['block'] if 'ansible.builtin.wait_for' in t)
    look['ansible.builtin.wait_for'].update(port=1, timeout=1)
    (env.dir / 'tasks').unlink()
    alerts, rows = tmp_path / 'alerts', tmp_path / 'rows'
    for path, tasks in {
            'common/resolve_semaphore_task': [],
            'common/notify': line(alerts, 'discord_status', 'discord_detail', 'discord_fields'),
            'restore/log_restore': line(rows, 'log_hostname', 'restore_status', 'restore_source_file', 'restore_detail'),
            'restore/restore_one_app': [{'ansible.builtin.set_fact': facts}] + [LOSE] * lose}.items():
        file = env.dir / 'tasks' / (path + '.yaml')
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(yaml.safe_dump(tasks))
    first = {'hosts': 'localhost', 'gather_facts': False, 'tasks': [
        {'ansible.builtin.set_fact': {'_run': RUN, '_restore_on': 'apps1'}}]}
    playbook = env.dir / 'restore_app.yaml'
    playbook.write_text(yaml.safe_dump([first, *plays], sort_keys=False))
    known = {'ansible_become': False, 'restore_app': 'web', 'backup_type': 'Servers',
             'app_definitions': {'web': {'stack': 'web'}}, 'db_servers': {}, 'discord_color_failure': 'red',
             'discord_color_success': 'green'}
    done = subprocess.run([PLAYBOOK_BIN, '-i', str(env.inventory), str(playbook), '-e', json.dumps(known)], cwd=env.dir,
                          env=env.env, capture_output=True, text=True, timeout=100, check=False)
    out = done.stdout + done.stderr
    return *([json.loads(x) for x in f.read_text().splitlines()] if f.exists() else [] for f in (alerts, rows)), out, done.returncode


FAR = {'_app_result': {'failed': False, 'detail': ''}, '_app_stopped': True, '_app_swapped': True, '_app_db_begun': True,
       '_app_back': False, '_db_changed': [], '_tree_id': 'r1', '_safety_dump_files': ['/tmp/keep/pre_restore_web.sql.gz']}


@pytest.mark.parametrize('facts,said,not_said', [
    ({'_app_result': {'failed': False, 'detail': ''}, '_app_stopped': False},
     ['apps1 stopped answering', 'The app was not stopped and nothing was changed'], ['run the same restore again']),
    (FAR, ['apps1 stopped answering', 'THE PREVIOUS DATA WAS NOT PUT BACK', '.restore-r1', 'pre_restore_web.sql.gz',
           'The restore of the databases had begun', 'restore_date=2027-01-03_010000'], ['nothing was changed']),
    (dict(FAR, _app_result={'failed': True, 'detail': 'The app does not run.'}),
     ['Before that the restore had failed: The app does not run.', 'THE PREVIOUS DATA WAS NOT PUT BACK'], ['had worked']),
    (dict(FAR, _app_result={'failed': True, 'detail': 'The app does not run.'}, _app_back=True),
     ['The previous data was put back; look whether the app runs'], ['.restore-r1', 'run the same restore again']),
    (dict(FAR, _app_result={'failed': False, 'detail': 'web runs on the backup run'}),
     ['The restore itself had worked: web runs on the backup run.'], ['NOT PUT BACK', 'run the same restore again']),
], ids=['before-the-stop', 'half-way', 'on-the-way-back', 'after-the-way-back', 'after-the-restore'])
def test_a_lost_host_is_reported(tmp_path, facts, said, not_said):
    alerts, rows, out, rc = lost(tmp_path, facts)
    assert rc != 0 and len(alerts) == len(rows) == 1, out
    text = alerts[0]['discord_fields'][0]['value']
    assert alerts[0]['discord_status'] == 'failed' and rows[0]['restore_status'] == 'failed'
    assert rows[0]['log_hostname'] == 'apps1' and rows[0]['restore_detail'] == text
    assert rows[0]['restore_source_file'] == 'files.tar.gz'
    assert [s for s in said if s not in text] == [] and [s for s in not_said if s in text] == [], text


@pytest.mark.parametrize('failed', [False, True])
def test_a_restore_that_kept_its_host_is_reported_once(tmp_path, failed):
    alerts, rows, out, rc = lost(tmp_path, {'_app_result': {'failed': failed, 'detail': 'x'}}, lose=False)
    assert (rc != 0) is failed, out
    assert [a['discord_status'] for a in alerts] == ['failed' if failed else 'successful'] and len(rows) == 1, out

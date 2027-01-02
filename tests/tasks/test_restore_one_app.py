"""tasks/restore/restore_one_app.yaml, run with ansible-playbook on scratch folders and a stub docker (roadmap B5).

An app of one container, one folder and one database. The live data says "live", the backup says "backup".
"""
import gzip
import hashlib
import shutil

import pytest
import yaml
from test_backup_restore_tasks import Env, PLAYBOOK_BIN, ROOT, debug, include, make_tar

pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN or not shutil.which('rsync'),
                                reason='ansible-playbook or rsync not installed')
POSTGRES = {'db_container_name': 'postgres', 'db_username': 'admin', 'db_password': 'pw', 'is_postgres': True,
            'is_mariadb': False}
MARIADB = {'db_container_name': 'mariadb', 'db_username': 'root', 'db_password': 'pw', 'is_postgres': False,
           'is_mariadb': True}


class App:
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        (self.env.dir / 'files').symlink_to(ROOT / 'files')
        self.entry = {}                                       # more keys for its entry in app_definitions
        self.data, self.work, self.keep = (tmp_path / n for n in ('appdata', 'work', 'keep'))
        self.folder = self.data / 'zipline'
        for path in (self.folder, self.work, self.keep):
            path.mkdir(parents=True)
        (self.folder / 'conf').write_text('live')
        self.sibling = self.data / 'zipline2' / 'conf'        # another app of the same archive, with a similar name
        self.sibling.parent.mkdir()
        self.sibling.write_text('live')
        self.archive = make_tar(tmp_path / 'files.tar.gz', [str(p).lstrip('/') for p in (self.folder / 'conf', self.sibling)])
        self.dump = tmp_path / 'dump.sql.gz'
        self.dump.write_bytes(gzip.compress(b'-- the backup of zipline\n' * 20 + b'-- dump complete\n'))

    def restore(self, env=None, **changes):
        part = {'path': str(self.archive), 'file': self.archive.name, 'size': self.archive.stat().st_size,
                'sha256': hashlib.sha256(self.archive.read_bytes()).hexdigest()}
        plan = {'stack': '', 'containers': ['Zipline'], 'paths': [str(self.folder)], 'health_url': '',
                'health_status': '200', 'health_timeout': 0}
        run = {'run': '2027-01-03_030000', 'files': {'appdata': {'docker_run': dict(part, **changes.pop('part', {}))},
                                                     'database': {'zipline': dict(
                                                         {'path': str(self.dump)}, **changes.pop('dump', {}))}}}
        task_vars = dict({'_app_name': 'zipline', '_app_plan': dict(plan, **changes.pop('plan', {})), '_app_run': run,
                          '_app_dir': str(self.work / 'run'), '_app_db_server': POSTGRES, '_app_db_host': 'localhost',
                          '_app_db_dir': str(self.work / 'run_db'), '_app_safety_dir': str(self.keep)}, **changes)
        rc, out = self.env.run(
            [include('tasks/restore/restore_one_app.yaml', **task_vars),
             debug('RESULT={{ "failed" if _app_result.failed else "ok" }}: {{ _app_result.detail }}')],
            play_vars={'docker_health_poll_timeout': 0, '_app_check_delay': 0, 'container_definitions': {},
                       'docker_appsdir': '/nowhere', 'platform_jobs': {'docker_run': {'src_raw_files': [str(self.data)]}},
                       'app_definitions': {'zipline': {'containers': ['Zipline'], **self.entry}},
                       'docker_maintenance_flag': str(self.work / 'flag')},
            env=dict({'TAR_PASSTHROUGH': '1'}, **(env or {})))
        assert rc == 0, out                       # it never fails itself: the caller reports first
        assert not (self.work / 'run').exists() and not (self.work / 'run_db').exists(), out
        assert self.sibling.read_text() == 'live'
        return next(line for line in out.splitlines() if 'RESULT=' in line), out

    def steps(self):
        """What happened to the container and its database, in order."""
        out = []
        for call in self.env.docker_calls():
            argv = call['argv']
            if argv[0] in ('stop', 'start'):
                out.append(argv[0])
            elif argv[0] == 'cp':
                out.append('restore ' + ('backup' if 'the backup of' in call['content_head'] else 'safety dump'))
            elif 'pg_dump' in argv or 'mysqldump' in argv:
                out.append('dump')
        return out

    def conf(self):
        return (self.folder / 'conf').read_text().split(' ')[0]     # make_tar writes "content of <path>"

    def previous(self):
        return sorted(p.name for p in self.data.iterdir() if p.name.startswith('.restore-'))


@pytest.fixture
def app(tmp_path):
    return App(tmp_path)


def test_folders_and_database_of_the_run(app):
    result, out = app.restore()
    assert 'ok: zipline runs on the backup run of 2027-01-03_030000' in result, out
    assert app.steps() == ['stop', 'dump', 'restore backup', 'start']
    assert app.conf() == 'content' and app.previous() == []
    assert len(list(app.keep.iterdir())) == 1


def test_an_app_that_does_not_run_gets_everything_back(app):
    result, out = app.restore(env={'APP_STATE': 'exited no-check'})
    assert 'failed: The app does not run: Zipline is exited no-check' in result, out
    assert 'The previous data was put back' in result
    assert app.steps() == ['stop', 'dump', 'restore backup', 'start', 'stop', 'restore safety dump', 'start']
    assert app.conf() == 'live' and app.previous() == []


def test_a_container_that_keeps_restarting_does_not_run(app):
    result, _ = app.restore(env={'APP_RESTARTS': '1'})
    assert 'the containers keep restarting' in result and app.conf() == 'live'


def test_no_safety_dump_no_database_touched(app):
    result, out = app.restore(env={'DUMP_MODE': 'fail'})
    assert 'failed: ' in result and 'The previous data was put back' in result, out
    assert app.steps() == ['stop', 'dump', 'stop', 'start']
    assert app.conf() == 'live'


@pytest.mark.parametrize('safety', [True, False], ids=['safety-dump', 'no-safety-dump'])
def test_a_load_that_left_the_database_as_it_was(app, safety):
    """PostgreSQL undoes a failed load itself. The old folders fit that database, with or without a safety dump."""
    result, out = app.restore(env={'RESTORE_FAIL': '1'}, **({} if safety else {'_app_safety_dir': ''}))
    assert "Restore database 'zipline' failed" in result and 'The previous data was put back' in result, out
    assert app.steps() == ['stop'] + ['dump'] * safety + ['restore backup', 'stop', 'start']
    assert app.conf() == 'live' and app.previous() == []


def test_the_way_back_fails_too(app):
    """MariaDB is empty after a failed load, and here the safety dump does not load either."""
    result, out = app.restore(env={'RESTORE_FAIL': '1'}, _app_db_server=MARIADB)
    assert 'PUTTING THE PREVIOUS DATA BACK FAILED TOO' in result, out
    assert app.steps() == ['stop', 'dump', 'restore backup', 'stop', 'restore safety dump', 'start']
    assert app.conf() == 'live'


def test_an_emptied_database_without_a_safety_dump(app):
    result, out = app.restore(env={'RESTORE_FAIL': '1'}, _app_db_server=MARIADB, _app_safety_dir='')
    assert 'Restored without a safety dump: database zipline, so nothing was put back' in result, out
    assert app.conf() == 'content' and app.previous()[0] in result


def test_only_the_start_fails_after_the_way_back(app):
    result, out = app.restore(env={'START_FAIL': '1'})
    assert 'The previous data was put back, BUT THE APP DOES NOT START' in result, out
    assert 'port is already allocated' in result and 'FAILED TOO' not in result
    assert app.conf() == 'live' and app.previous() == []


def test_without_a_health_check_the_previous_folders_stay(app):
    result, out = app.restore(env={'APP_STATE': 'running no-check'})
    assert 'ok: ' in result and 'nothing says whether the app works' in result and app.previous()[0] in result, out
    assert app.conf() == 'content'


@pytest.mark.parametrize('content,changes,reason', [
    (b'-- the backup of zipline\n-- dump complete\n', {'dump': {'sha256': 'f' * 64}}, 'the checksum differs from the manifest'),
    (b'-- the backup of zipline\n' * 20, {}, 'is cut off'),
    (None, {}, 'is damaged'),
], ids=['other-file', 'cut-off', 'damaged'])
def test_a_bad_dump_does_not_stop_the_app(app, content, changes, reason):
    app.dump.write_bytes(gzip.compress(content) if content else app.dump.read_bytes()[:-12])
    result, out = app.restore(**changes)
    assert 'failed: ' in result and reason in result and 'nothing was changed' in result, out
    assert app.steps() == [] and app.conf() == 'live'


def test_without_a_safety_dump_nothing_is_mixed(app):
    """Restored databases cannot go back, so the folders stay restored too, with the previous ones beside them."""
    result, out = app.restore(env={'APP_STATE': 'exited no-check'}, _app_safety_dir='')
    assert 'nothing was put back' in result and app.previous()[0] in result, out
    assert app.steps() == ['stop', 'restore backup', 'start', 'start']
    assert app.conf() == 'content'
    assert (app.data / app.previous()[0] / 'old' / 'zipline' / 'conf').read_text() == 'live'


@pytest.mark.parametrize('changes,reason', [
    ({'plan': {'paths': ['/opt/other']}}, 'not in it: /opt/other'),
    ({'part': {'sha256': 'f' * 64}}, 'the checksum differs from the manifest'),
    ({'part': {'size': 10 ** 18}}, 'GB free on'),
], ids=['folder-not-in-the-archive', 'damaged-copy', 'no-room'])
def test_what_can_be_checked_is_checked_before_the_app_stops(app, changes, reason):
    result, out = app.restore(**changes)
    assert 'failed: ' in result and reason in result and 'nothing was changed' in result, out
    assert app.steps() == [] and app.conf() == 'live'


def test_the_previous_folders_can_stay(app):
    result, _ = app.restore(_app_keep=True)
    assert 'ok: ' in result and app.previous()[0] in result
    assert app.conf() == 'content'


def test_an_app_with_only_databases(app):
    """dev_ledgr: no folder, no container."""
    result, out = app.restore(plan={'paths': [], 'containers': []})
    assert 'ok: ' in result, out
    assert app.steps() == ['dump', 'restore backup'] and app.conf() == 'live'


def test_a_password_in_a_restored_file_is_the_one_of_today(app):
    """CrowdSec came back with the database password of the day of the backup, and could not sign in."""
    app.entry = {'config_app': 'zip'}
    (app.env.dir / 'vars').unlink()
    (app.env.dir / 'vars/configs/apps').mkdir(parents=True)
    templates = app.env.dir / 'templates'
    templates.mkdir()
    (templates / 'login.j2').write_text('password {{ secret_word }}\n')
    (app.env.dir / 'vars/configs/apps/zip.yaml').write_text(yaml.safe_dump({'secret_word': 'today', 'app_config': {
        'folders': [{'path': str(app.folder / 'new'), 'mode': '0755'}],
        'files': [{'src': 'login.j2', 'dest': str(app.folder / 'new/login'), 'mode': '0600', 'secret': True},
                  {'src': 'login.j2', 'dest': str(app.sibling), 'mode': '0600'}],      # another app's: not touched
        'lines': [{'dest': str(app.folder / 'conf'), 'regexp': '^content of ', 'line': 'password {{ secret_word }}',
                   'secret': True}]}}))
    result, out = app.restore()
    assert 'ok: ' in result, out
    assert (app.folder / 'new/login').read_text() == 'password today\n'
    assert (app.folder / 'conf').read_text() == 'password today\n'
    assert app.steps() == ['stop', 'dump', 'restore backup', 'start']      # written before the start, no extra restart

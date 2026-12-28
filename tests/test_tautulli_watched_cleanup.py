"""files/tautulli/tautulli_watched_cleanup.py deletes only what its own library section allows (remediation #54), and a
container restart does not lose a pending deletion.

Tautulli runs the script per watched event with {rating_key} {section_id}. The argument is only a first filter: the
item's own section, re-read with get_metadata right before deleting, must be in TAUTULLI_CLEANUP_SECTION_IDS. The
HTTP layer is faked (no network, no Tautulli, no Plex) and time.sleep is a no-op.
The last tests hold the IaC side: the tautulli definition deploys the script into /config/scripts without a restart.
"""

import importlib.util
import io
import json
import logging
import urllib.error
from pathlib import Path

import pytest
import yaml
from ansible.plugins.loader import init_plugin_loader
from ansible.template import Templar, trust_as_template

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('tautulli_watched_cleanup', ROOT / 'files' / 'tautulli' / 'tautulli_watched_cleanup.py')
twc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(twc)

ALLOWED = ['6', '3']
NOW = 1_800_000_000.0


class Killed(Exception):
    """The container restarts while the script sleeps."""


class FakeApi:
    """Stands in for http_get_json / http_delete / http_status. metadata maps rating_key -> the get_metadata data,
    or an exception to raise for that key."""

    def __init__(self, metadata, plex_status=200):
        self.metadata = metadata
        self.plex_status = plex_status
        self.delete_error = None
        self.deleted = []       # Plex DELETE calls that worked (rating keys)
        self.gets = []

    def get_json(self, url, params, timeout=None):
        self.gets.append(params)
        assert url.endswith('/api/v2') and params['cmd'] == 'get_metadata'
        value = self.metadata[params['rating_key']]
        if isinstance(value, Exception):
            raise value
        return {'response': {'result': 'success', 'message': None, 'data': value}}

    def delete(self, url, params, timeout=None):
        if self.delete_error:
            raise self.delete_error
        self.deleted.append(url.rsplit('/', 1)[1])

    def status(self, url, params, timeout=None):
        return self.plex_status


@pytest.fixture
def config(tmp_path):
    return {'TAUTULLI_URL': 'http://tautulli.invalid', 'TAUTULLI_API_KEY': 'k', 'PLEX_URL': 'http://plex.invalid',
            'PLEX_TOKEN': 't', 'SECTION_IDS': list(ALLOWED), 'MIN_HOURS_SINCE_WATCHED': 3.0,
            'LOG_FILE': str(tmp_path / 'log')}


@pytest.fixture
def fake(monkeypatch):
    def install(metadata, plex_status=200):
        api = FakeApi(metadata, plex_status)
        monkeypatch.setattr(twc, 'http_get_json', api.get_json)
        monkeypatch.setattr(twc, 'http_delete', api.delete)
        monkeypatch.setattr(twc, 'http_status', api.status)
        monkeypatch.setattr(twc.time, 'time', lambda: NOW)
        monkeypatch.setattr(twc.time, 'sleep', lambda s: api.gets.append({'slept': s}))
        return api
    return install


@pytest.fixture(autouse=True)
def _log(caplog):
    caplog.set_level(logging.INFO, logger='tautulli_watched_cleanup')


def _item(section_id, watched=True):
    return {'title': 'An item', 'section_id': section_id, 'last_viewed_at': '1700000000' if watched else '',
            'media_info': [{'parts': [{'file': '/video/An item.mkv'}]}]}


def _pending(config):
    folder = Path(twc.pending_dir(config))
    return {p.name: float(p.read_text()) for p in folder.iterdir()} if folder.exists() else {}


def test_allowed_section_deleted_after_wait(config, fake, caplog):
    api = fake({'100': _item('6')})
    twc.watched_event(config, '100', '6')
    assert api.gets[0] == {'slept': 3.0 * 3600}         # waited before the re-check
    assert api.deleted == ['100']
    assert _pending(config) == {}
    assert 'deleted through Plex' in caplog.text


def test_own_section_not_allowed_is_not_deleted_even_if_argument_is(config, fake, caplog):
    api = fake({'100': _item('1')})                     # e.g. a Movies library
    twc.watched_event(config, '100', '6')               # forged/wrong argument names an allowed section
    assert api.deleted == [] and _pending(config) == {}
    assert 'NOT deleting' in caplog.text


@pytest.mark.parametrize('section', [None, '', '63', ' 6'])
def test_missing_or_lookalike_section_is_not_deleted(config, fake, section):
    api = fake({'100': _item(section)})
    twc.watched_event(config, '100', '6')
    assert api.deleted == []


def test_integer_section_from_api_still_matches(config, fake):
    api = fake({'100': _item(3)})
    twc.watched_event(config, '100', '3')
    assert api.deleted == ['100']


def test_argument_section_not_allowed_is_ignored_without_lookup(config, fake):
    api = fake({'100': _item('6')})
    twc.watched_event(config, '100', '1')
    assert api.deleted == [] and api.gets == [] and _pending(config) == {}


def test_no_longer_watched_is_not_deleted(config, fake):
    api = fake({'100': _item('6', watched=False)})
    twc.watched_event(config, '100', '6')
    assert api.deleted == [] and _pending(config) == {}


@pytest.mark.parametrize('error', [twc.RequestError('timed out'), twc.TautulliError('Invalid apikey', status=401)])
def test_api_errors_delete_nothing_and_stay_pending(config, fake, caplog, error):
    api = fake({'100': error}, plex_status=200)
    twc.watched_event(config, '100', '6')
    assert api.deleted == [] and list(_pending(config)) == ['100']
    assert 'will retry' in caplog.text
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_failed_plex_delete_stays_pending(config, fake, caplog):
    api = fake({'100': _item('6')})
    api.delete_error = twc.RequestError('HTTP Error 503')
    twc.watched_event(config, '100', '6')
    assert list(_pending(config)) == ['100'] and 'Plex did not delete' in caplog.text


def test_item_gone_from_plex_is_info_not_error(config, fake, caplog):
    api = fake({'100': twc.TautulliError('Unable to retrieve metadata', status=400)}, plex_status=404)
    twc.watched_event(config, '100', '6')
    assert api.deleted == [] and _pending(config) == {}
    assert 'no longer in Plex' in caplog.text
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


def test_plex_unreachable_is_not_proof_of_gone(config, fake, caplog, monkeypatch):
    api = fake({'100': twc.TautulliError('Unable to retrieve metadata', status=400)})

    def unreachable(*a, **k):
        raise twc.RequestError('connection refused')
    monkeypatch.setattr(twc, 'http_status', unreachable)
    twc.watched_event(config, '100', '6')
    assert api.deleted == [] and list(_pending(config)) == ['100']
    assert any(r.levelno == logging.ERROR for r in caplog.records)


# ── A restart during the wait ──

def _killed_while_waiting(config, monkeypatch, key='100', section='6'):
    def sleep(seconds):
        raise Killed
    with monkeypatch.context() as m:
        m.setattr(twc.time, 'sleep', sleep)
        with pytest.raises(Killed):
            twc.watched_event(config, key, section)


@pytest.mark.parametrize('section', ['6', '1'])         # the next event may come from any library
def test_restart_during_wait_is_caught_up_by_the_next_event(config, fake, monkeypatch, section):
    api = fake({'100': _item('6'), '200': _item(section)})
    _killed_while_waiting(config, monkeypatch)
    assert _pending(config) == {'100': NOW + 3 * 3600} and api.deleted == []
    monkeypatch.setattr(twc.time, 'time', lambda: NOW + 5 * 3600)
    twc.watched_event(config, '200', section)
    assert api.deleted == (['100', '200'] if section == '6' else ['100'])
    assert _pending(config) == {}


@pytest.mark.parametrize('later', [3600, 3 * 3600 + 60])    # not due yet / due, but its own process goes first
def test_a_deletion_that_is_not_overdue_is_left_to_its_own_process(config, fake, monkeypatch, later):
    api = fake({'100': _item('6')})
    _killed_while_waiting(config, monkeypatch)
    monkeypatch.setattr(twc.time, 'time', lambda: NOW + later)
    twc.watched_event(config, '200', '1')
    assert api.deleted == [] and list(_pending(config)) == ['100']


def test_overdue_item_gets_the_same_checks(config, fake, monkeypatch):
    api = fake({'100': _item('1'), '101': _item('6', watched=False)})
    _killed_while_waiting(config, monkeypatch, '100')
    _killed_while_waiting(config, monkeypatch, '101')
    monkeypatch.setattr(twc.time, 'time', lambda: NOW + 5 * 3600)
    twc.watched_event(config, '200', '1')
    assert api.deleted == [] and _pending(config) == {}


def test_unreadable_pending_file_does_not_block_the_others(config, fake, monkeypatch, caplog):
    api = fake({'100': _item('6')})
    _killed_while_waiting(config, monkeypatch)
    (Path(twc.pending_dir(config)) / '099').write_text('')
    monkeypatch.setattr(twc.time, 'time', lambda: NOW + 5 * 3600)
    twc.watched_event(config, '200', '1')
    assert api.deleted == ['100'] and 'cannot read the pending file' in caplog.text


def test_unwritable_pending_folder_still_deletes_after_the_wait(config, fake, caplog):
    Path(twc.pending_dir(config)).write_text('a file, not a folder')
    api = fake({'100': _item('6')})
    twc.watched_event(config, '100', '6')
    assert api.deleted == ['100'] and 'a restart would lose it' in caplog.text


# ── Dry run and arguments ──

def test_dry_run_deletes_and_saves_nothing(config, fake, caplog):
    api = fake({'100': _item('6')})
    twc.dry_run_event(config, '100', '6')
    assert api.deleted == [] and _pending(config) == {}
    assert not any('slept' in g for g in api.gets)      # no wait either
    assert '[dry-run] would sleep' in caplog.text


def test_dry_run_reports_section_refusal(config, fake, caplog):
    fake({'100': _item('1')})
    twc.dry_run_event(config, '100', '6')
    assert '[dry-run] would NOT delete' in caplog.text


@pytest.mark.parametrize('argv', [['../100', '6'], ['100'], ['--scan']])
def test_bad_arguments_are_refused(monkeypatch, argv):
    monkeypatch.setattr(twc.sys, 'argv', ['script', *argv])
    with pytest.raises(SystemExit) as exc:
        twc.main()
    assert exc.value.code == 2


def test_tautulli_400_body_becomes_tautulli_error(config, monkeypatch):
    """Tautulli's API v2 answers a failed command with HTTP 400 and a JSON body; urllib raises on the 400, so the
    message must come from the error body (it was dropped before, leaving only 'HTTP Error 400: Bad Request')."""
    body = json.dumps({'response': {'result': 'error', 'message': 'Unable to retrieve metadata', 'data': {}}})

    def urlopen(url, timeout=None):
        raise urllib.error.HTTPError(url, 400, 'Bad Request', {}, io.BytesIO(body.encode()))
    monkeypatch.setattr(twc.urllib.request, 'urlopen', urlopen)
    with pytest.raises(twc.TautulliError) as exc:
        twc.get_item_metadata(config, '100')
    assert str(exc.value) == 'Unable to retrieve metadata' and exc.value.status == 400


def test_non_json_http_error_stays_request_error(config, monkeypatch):
    def urlopen(url, timeout=None):
        raise urllib.error.HTTPError(url, 502, 'Bad Gateway', {}, io.BytesIO(b'<html>'))
    monkeypatch.setattr(twc.urllib.request, 'urlopen', urlopen)
    with pytest.raises(twc.RequestError) as exc:
        twc.get_item_metadata(config, '100')
    assert exc.value.status == 502


# ── IaC: the tautulli definition deploys the script, and a changed copy restarts nothing ──

CONTAINERS = yaml.safe_load((ROOT / 'vars/definitions/container_definitions.yaml').read_text())['container_definitions']


def test_definition_copies_script_into_config_scripts():
    tautulli = CONTAINERS['tautulli']
    (entry,) = tautulli['copy_files']
    assert entry['src'] == 'files/tautulli/tautulli_watched_cleanup.py' and (ROOT / entry['src']).is_file()
    assert entry['restart'] is False
    host_dir, container_dir = next(v.split(':')[:2] for v in tautulli['compose']['volumes'] if v.endswith(':/config'))
    assert container_dir == '/config'
    assert entry['dest'] == host_dir + '/scripts/tautulli_watched_cleanup.py'
    # The log and the pending folder sit next to it, inside the same mount: they outlive the container.
    assert tautulli['env']['TAUTULLI_CLEANUP_LOG_FILE'] == '/config/scripts/tautulli_watched_cleanup.log'


def _task(prefix):
    tasks = yaml.safe_load((ROOT / 'roles/docker_stacks/tasks/deploy_one.yaml').read_text())
    (task,) = [t for t in tasks if str(t.get('name', '')).startswith(prefix)]
    return task


def test_restart_false_copy_restarts_nothing():
    """The role's own collect and restart expressions: every copied file changed, only the default entries restart."""
    init_plugin_loader()
    defs = {
        'tautulli': {'stack': 'media', 'copy_files': [{'src': 'a.py', 'dest': '${APPSDIR}/t/a.py', 'restart': False}]},
        'feed': {'stack': 'media', 'copy_files': [{'src': 'b.py', 'dest': '${APPSDIR}/f/b.py'}]},
        'other': {'stack': 'apps', 'copy_files': [{'src': 'c.py', 'dest': '${APPSDIR}/o/c.py'}]},
    }
    templar = Templar(variables={'container_definitions': defs, '_current_stack': 'media'})
    collect = _task('Collect repo copy_files')['ansible.builtin.set_fact']['_docker_stacks_copy_files']
    files = templar.template(trust_as_template(collect))
    assert [f['container'] for f in files] == ['tautulli', 'feed']
    results = [{'changed': True, 'item': f} for f in files]
    templar = Templar(variables={'_docker_stacks_copy_result': {'results': results}})
    loop = _task('Restart containers whose copied files changed')['loop']
    assert templar.template(trust_as_template(loop)) == ['feed']

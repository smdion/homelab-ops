"""files/tautulli/tautulli_watched_cleanup.py deletes only what its own library section allows (remediation #54).

Tautulli runs the script per watched event with {rating_key} {section_id}. The argument is only a first filter: the
item's own section, re-read with get_metadata right before deleting, must be in TAUTULLI_CLEANUP_SECTION_IDS. The
HTTP layer is faked (no network, no Tautulli, no Plex), time.sleep is a no-op and the "media files" are temp files.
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


class FakeApi:
    """Stands in for http_get_json / http_delete / http_status. metadata maps rating_key -> the get_metadata data,
    or an exception to raise for that key."""

    def __init__(self, metadata, plex_status=200):
        self.metadata = metadata
        self.plex_status = plex_status
        self.deleted = []       # Plex metadata DELETE calls (rating keys)
        self.gets = []

    def get_json(self, url, params, timeout=None):
        self.gets.append(params)
        assert url.endswith('/api/v2') and params['cmd'] == 'get_metadata'
        value = self.metadata[params['rating_key']]
        if isinstance(value, Exception):
            raise value
        return {'response': {'result': 'success', 'message': None, 'data': value}}

    def delete(self, url, params, timeout=None):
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
        monkeypatch.setattr(twc.time, 'sleep', lambda s: api.gets.append({'slept': s}))
        return api
    return install


@pytest.fixture(autouse=True)
def _log(caplog):
    caplog.set_level(logging.INFO, logger='tautulli_watched_cleanup')


def _item(tmp_path, section_id, name='video.mkv', watched=True):
    media = tmp_path / name
    media.write_text('x')
    return media, {'title': 'An item', 'section_id': section_id, 'last_viewed_at': '1700000000' if watched else '',
                   'media_info': [{'parts': [{'file': str(media)}]}]}


def test_allowed_section_deleted_after_wait(tmp_path, config, fake):
    media, data = _item(tmp_path, '6')
    api = fake({'100': data})
    twc.event_mode(config, '100', '6', dry_run=False)
    assert {'slept': 3.0 * 3600} in api.gets            # waited before the re-check
    assert not media.exists()
    assert api.deleted == ['100']


def test_own_section_not_allowed_is_not_deleted_even_if_argument_is(tmp_path, config, fake, caplog):
    media, data = _item(tmp_path, '1')                  # e.g. a Movies library
    api = fake({'100': data})
    twc.event_mode(config, '100', '6', dry_run=False)   # forged/wrong argument names an allowed section
    assert media.exists()
    assert api.deleted == []
    assert 'NOT deleting' in caplog.text


@pytest.mark.parametrize('section', [None, '', '63', ' 6'])
def test_missing_or_lookalike_section_is_not_deleted(tmp_path, config, fake, section):
    media, data = _item(tmp_path, section)
    api = fake({'100': data})
    twc.event_mode(config, '100', '6', dry_run=False)
    assert media.exists() and api.deleted == []


def test_integer_section_from_api_still_matches(tmp_path, config, fake):
    media, data = _item(tmp_path, 3)
    api = fake({'100': data})
    twc.event_mode(config, '100', '3', dry_run=False)
    assert not media.exists() and api.deleted == ['100']


def test_argument_section_not_allowed_is_ignored_without_lookup(tmp_path, config, fake):
    media, data = _item(tmp_path, '6')
    api = fake({'100': data})
    twc.event_mode(config, '100', '1', dry_run=False)
    assert media.exists() and api.deleted == [] and api.gets == []


def test_no_longer_watched_is_not_deleted(tmp_path, config, fake):
    media, data = _item(tmp_path, '6', watched=False)
    api = fake({'100': data})
    twc.event_mode(config, '100', '6', dry_run=False)
    assert media.exists() and api.deleted == []


@pytest.mark.parametrize('error', [twc.RequestError('timed out'), twc.TautulliError('Invalid apikey', status=401)])
def test_api_errors_abort_without_deleting(tmp_path, config, fake, caplog, error):
    api = fake({'100': error}, plex_status=200)
    twc.event_mode(config, '100', '6', dry_run=False)
    assert api.deleted == []
    assert 'aborting deletion' in caplog.text
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_item_gone_from_plex_is_info_not_error(config, fake, caplog):
    api = fake({'100': twc.TautulliError('Unable to retrieve metadata', status=400)}, plex_status=404)
    twc.event_mode(config, '100', '6', dry_run=False)
    assert api.deleted == []
    assert 'no longer in Plex' in caplog.text
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


def test_plex_unreachable_is_not_proof_of_gone(config, fake, caplog, monkeypatch):
    api = fake({'100': twc.TautulliError('Unable to retrieve metadata', status=400)})

    def unreachable(*a, **k):
        raise twc.RequestError('connection refused')
    monkeypatch.setattr(twc, 'http_status', unreachable)
    twc.event_mode(config, '100', '6', dry_run=False)
    assert api.deleted == []
    assert any(r.levelno == logging.ERROR for r in caplog.records)


def test_dry_run_deletes_nothing(tmp_path, config, fake, caplog):
    media, data = _item(tmp_path, '6')
    api = fake({'100': data})
    twc.event_mode(config, '100', '6', dry_run=True)
    assert media.exists() and api.deleted == []
    assert not any('slept' in g for g in api.gets)      # no wait either
    assert '[dry-run] would sleep' in caplog.text


def test_dry_run_reports_section_refusal(tmp_path, config, fake, caplog):
    media, data = _item(tmp_path, '1')
    fake({'100': data})
    twc.event_mode(config, '100', '6', dry_run=True)
    assert media.exists() and '[dry-run] would NOT delete' in caplog.text


def test_scan_mode_checks_own_section_too(tmp_path, config, fake, monkeypatch):
    ok_media, ok = _item(tmp_path, '6', 'ok.mkv')
    bad_media, bad = _item(tmp_path, '1', 'bad.mkv')
    api = fake({'1': ok, '2': bad})
    rows = {'6': [{'rating_key': '1', 'play_count': 1, 'last_played': 1},      # watched long ago
                  {'rating_key': '2', 'play_count': 1, 'last_played': 1}], '3': []}
    monkeypatch.setattr(twc, 'get_section_items', lambda cfg, section_id: rows[section_id])
    twc.scan_mode(config, dry_run=False)
    assert not ok_media.exists() and bad_media.exists()
    assert api.deleted == ['1']


def test_scan_dry_run_deletes_nothing(tmp_path, config, fake, monkeypatch):
    media, data = _item(tmp_path, '6')
    api = fake({'1': data})
    monkeypatch.setattr(twc, 'get_section_items',
                        lambda cfg, sid: [{'rating_key': '1', 'play_count': 1, 'last_played': 1}] if sid == '6' else [])
    twc.scan_mode(config, dry_run=True)
    assert media.exists() and api.deleted == []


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
    # The log the script writes sits next to it, inside the same mount.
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

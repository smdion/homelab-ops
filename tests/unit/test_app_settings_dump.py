"""files/media_settings/app_settings_dump.py and its way into the media settings report."""

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
for _d in ('files/media_settings', 'filter_plugins'):
    sys.path.insert(0, str(ROOT / _d))

import app_settings_dump as dumper  # noqa: E402
from media_settings import fingerprint, media_settings_dumps, media_settings_report  # noqa: E402

CONFIG = yaml.safe_load((ROOT / 'vars/configs/records/media_apps.yaml').read_text())
SMART_HOME = yaml.safe_load((ROOT / 'vars/configs/records/smart_home.yaml').read_text())


@pytest.fixture
def files(tmp_path):
    (tmp_path / 'settings.json').write_text(json.dumps({'main': {'localLogin': False}, 'apiKey': 'hidden'}))
    (tmp_path / 'config.ini').write_text('[General]\nhttp_root = /t\n[[odd]]\nx = 100%\n[Other]\ny = 1\n')
    with closing(sqlite3.connect(tmp_path / 'app.db')) as db:
        db.executescript("""
            create table general (id text, dry_run int); insert into general values ('g', 0);
            create table notifiers (id int, friendly_name text, on_watched int); insert into notifiers values (1, 'Clean', 1);
            create table empty (id int); create table history (id int); insert into history values (1);""")
    return tmp_path


def dump(files, *sections):
    return dumper.dump({'sections': list(sections), 'sources': [
        {'kind': 'json', 'path': str(files / 'settings.json')}, {'kind': 'ini', 'path': str(files / 'config.ini')},
        {'kind': 'sqlite', 'path': str(files / 'app.db')}]})


def test_only_the_sections_asked_for(files):
    assert dump(files, 'main', 'General', 'general', 'notifiers', 'empty', 'nosuch') == {
        'main': {'localLogin': False}, 'General': {'http_root': '/t'}, 'general': {'id': 'g', 'dry_run': 0},
        'notifiers': [{'id': 1, 'friendly_name': 'Clean', 'on_watched': 1}], 'empty': []}


def test_yaml_and_lines(tmp_path):
    (tmp_path / 'z.yaml').write_text('permit_join: false\nadvanced: {channel: 20}\ndevices: {a: {}}\n')
    (tmp_path / 'm.conf').write_text('# comment\n\nlistener 1883\n  log_type error\nlog_type warning\n')
    (tmp_path / 'passwd').write_text('user:$7$hash\n')
    assert dumper.dump({'sections': ['top', 'advanced', 'config', 'passwd'], 'sources': [
        {'kind': 'yaml', 'path': str(tmp_path / 'z.yaml')},
        {'kind': 'lines', 'path': str(tmp_path / 'm.conf'), 'section': 'config'},
        {'kind': 'lines', 'path': str(tmp_path / 'passwd'), 'section': 'passwd'}]}) == {
            'top': {'permit_join': False}, 'advanced': {'channel': 20},
            'config': {'listener': '1883', 'log_type': ['error', 'warning']}, 'passwd': {'user:$7$hash': ''}}


def test_a_missing_file_is_an_error_and_is_not_created(tmp_path):
    for kind in ('json', 'yaml', 'lines', 'ini', 'sqlite'):
        with pytest.raises((OSError, sqlite3.OperationalError)):
            dumper.dump({'sections': ['x'], 'sources': [{'kind': kind, 'path': str(tmp_path / 'none'), 'section': 'x'}]})
    assert list(tmp_path.iterdir()) == []


def test_postgres_runs_the_query_in_the_container(monkeypatch):
    calls = []

    class Done:
        stdout = '{"oauth": {"enabled": true}}\n'

    monkeypatch.setattr(dumper.subprocess, 'run', lambda argv, **kw: calls.append((argv, kw)) or Done)
    src = {'kind': 'postgres', 'container': 'pg', 'database': 'immich', 'query': 'select 1'}
    assert dumper.dump({'sources': [src], 'sections': ['oauth', 'server']}) == {'oauth': {'enabled': True}}
    assert calls[0][0][:3] == ['docker', 'exec', 'pg'] and calls[0][0][-1] == 'select 1' and calls[0][1]['check'] is True


def test_the_report_over_a_dump(files):
    settings = {'app': {'main': {'localLogin': False}, 'general': {'dry_run': 0},
                        'notifiers': {'Clean': {'on_watched': 1}}, 'nosuch': {'x': 1}}}
    prints = {'app': {'notifiers': fingerprint([{'friendly_name': 'Clean', 'on_watched': 1}])}}
    results = [{'item': 'app', 'stdout': json.dumps(dump(files, 'main', 'general', 'notifiers', 'nosuch'))}]
    live = media_settings_dumps(results, settings, prints)
    assert media_settings_report(live, settings, prints) == {'drift': ['app nosuch.x: gone'], 'record': {}}
    settings['app'].pop('nosuch')
    settings['app']['general']['dry_run'] = 1
    assert media_settings_report(live, settings, prints)['drift'] == ['app general.dry_run: 0, recorded 1']


def test_every_recorded_app_has_exactly_one_way_to_be_read():
    api, by_file = set(CONFIG['media_settings_apps']), set(CONFIG['media_settings_files'])
    assert not api & by_file
    assert api | by_file == set(CONFIG['media_settings']) and set(CONFIG['media_fingerprints']) <= api | by_file
    home = set(SMART_HOME['smart_home_settings_files'])
    assert home == set(SMART_HOME['smart_home_settings']) >= set(SMART_HOME['smart_home_fingerprints'])
    assert not home & (api | by_file)      # the check joins the two files: the same name in both would lose one
    files = [*CONFIG['media_settings_files'].values(), *SMART_HOME['smart_home_settings_files'].values()]
    assert {s['kind'] for f in files for s in f['sources']} <= set(dumper.READERS)

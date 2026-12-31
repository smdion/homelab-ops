"""The weekly unRAID settings report (plan PR 20c): files/unraid/unraid_settings.py prints only what it was asked for, and
unraid_settings_report names each kind of difference."""

import copy
import hashlib
import importlib.util
import io
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = _load('unraid_settings_script', 'files/unraid/unraid_settings.py')
flt = _load('unraid_settings_filter', 'filter_plugins/unraid_settings.py')
SETTINGS = yaml.safe_load((ROOT / 'vars/configs/records/unraid_settings.yaml').read_text())['unraid_settings']
SCRIPTS = yaml.safe_load((ROOT / 'vars/definitions/generated/derived_definitions.yaml').read_text())['unraid_host_user_scripts']
SRC = 'files/unraid/user_scripts/restart_services.sh'
CRON = ('# Generated cron schedule for user.scripts\n'
        '*/10 * * * * /usr/local/emhttp/plugins/user.scripts/startCustom.php '
        '/boot/config/plugins/user.scripts/scripts/two words/script > /dev/null 2>&1\n')


@pytest.fixture
def plugins(tmp_path):
    base = tmp_path / 'user.scripts'
    for name in ('two words', 'daily one'):
        (base / 'scripts' / name).mkdir(parents=True)
        (base / 'scripts' / name / 'script').write_text('#!/bin/bash\nsecret-token')
    prefix = '/boot/config/plugins/user.scripts/scripts/'
    (base / 'schedule.json').write_text(json.dumps({
        prefix + 'two words/script': {'frequency': 'custom', 'custom': '0 0 * * *'},
        prefix + 'daily one/script': {'frequency': 'daily', 'custom': '0 4 * * *'},
        prefix + 'deleted/script': {'frequency': 'weekly', 'custom': ''}}))
    (base / 'customSchedule.cron').write_text(CRON)
    agents = tmp_path / 'dynamix/notifications/agents'
    agents.mkdir(parents=True)
    (agents / 'Discord.sh').write_text('WEBHOOK=secret-token')
    return tmp_path


def test_user_scripts_reads_what_cron_really_runs(plugins):
    sha = hashlib.sha256(b'#!/bin/bash\nsecret-token').hexdigest()
    assert script.user_scripts(plugins / 'user.scripts') == {
        'two words': {'frequency': 'custom', 'cron': '*/10 * * * *', 'sha256': sha},
        'daily one': {'frequency': 'daily', 'cron': None, 'sha256': sha}}


def test_only_the_named_settings_are_printed(plugins, tmp_path, monkeypatch, capsys):
    cfg = tmp_path / 'ups.cfg'
    cfg.write_text('MODE="netserver"\nMONPASS="secret-token"\n[notify]\nnormal="4"\n')
    monkeypatch.setattr(script, 'PLUGINS', plugins)
    monkeypatch.setattr(script.urllib.request, 'urlopen', lambda *a, **k: io.BytesIO(
        b'{"settings": {"metrics": {"notify_level": 2, "other": "secret-token"}}}'))
    monkeypatch.setattr(script.sys, 'argv', ['x', json.dumps(
        {'files': {str(cfg): ['MODE', 'notify.normal', 'ABSENT']}, 'scrutiny': ['notify_level']})])
    script.main()
    text = capsys.readouterr().out
    assert 'secret-token' not in text
    out = json.loads(text)
    assert out['files'][str(cfg)] == {'MODE': 'netserver', 'notify.normal': '4', 'ABSENT': None}
    assert out['agents'] == ['Discord.sh'] and out['scrutiny'] == {'notify_level': 2}


def test_no_secret_is_requested():
    for host in SCRIPTS:
        for keys in flt.unraid_settings_request(flt.unraid_settings_for(SETTINGS, host))['files'].values():
            assert not [k for k in keys if re.search('pass|user$|token|webhook|key', k, re.I)]


def test_host_settings_are_added_to_the_shared_ones():
    docker = flt.unraid_settings_for(SETTINGS, 'liberty')['files']['/boot/config/docker.cfg']
    assert docker['DOCKER_IMAGE_SIZE'] == '20' and docker['DOCKER_LOG_SIZE'] == '50m'
    assert 'DOCKER_IMAGE_SIZE' not in SETTINGS['all']['files']['/boot/config/docker.cfg']


def test_every_src_exists_and_unraid_gets_a_shebang():
    for scripts in SCRIPTS.values():
        for entry in scripts.values():
            if 'src' in entry:
                assert (ROOT / entry['src']).read_text().startswith('#!/bin/bash\n')


HASHES = {e['src']: 'h' for s in SCRIPTS.values() for e in s.values() if 'src' in e}


def _live(host):
    wanted = flt.unraid_settings_for(SETTINGS, host)
    return {'files': copy.deepcopy(wanted['files']), 'agents': ['Discord.sh'], 'scrutiny': dict(wanted['scrutiny']),
            'user_scripts': {n: {'frequency': e['frequency'], 'cron': e.get('cron'), 'sha256': 'h'}
                             for n, e in SCRIPTS[host].items()}}


def _report(host, live):
    return flt.unraid_settings_report([{'item': host, 'stdout': json.dumps(live)}], SETTINGS, SCRIPTS, HASHES)


def test_matching_hosts_have_no_drift():
    assert [_report(h, _live(h)) for h in SCRIPTS] == [[], []]


@pytest.mark.parametrize('host, change, line', [
    ('redemption', lambda v: v['files']['/boot/config/docker.cfg'].update(DOCKER_LOG_SIZE='10m'),
     'redemption docker.cfg: DOCKER_LOG_SIZE is 10m, want 50m'),
    ('redemption', lambda v: v['files']['/boot/config/plugins/nut-dw/nut-dw.cfg'].update(SERVICE=None),
     'redemption nut-dw.cfg: SERVICE is not set, want enable'),
    ('liberty', lambda v: v['agents'].clear(), 'liberty notification agent Discord.sh is not enabled'),
    ('liberty', lambda v: v['agents'].append('Slack.sh'),
     'liberty notification agent Slack.sh is not in the definitions'),
    ('liberty', lambda v: v['scrutiny'].update(repeat_notifications=False),
     'liberty Scrutiny: repeat_notifications is False, want True'),
    ('liberty', lambda v: v['user_scripts'].pop('fast-check'), 'liberty user script fast-check: missing on the host'),
    ('liberty', lambda v: v['user_scripts'].update(new={'frequency': 'daily', 'cron': None, 'sha256': 'x'}),
     'liberty user script new: not in hosts.yaml'),
    ('liberty', lambda v: v['user_scripts']['fast-check'].update(frequency='disabled', cron=None),
     'liberty user script fast-check: schedule is disabled, want custom'),
    ('liberty', lambda v: v['user_scripts']['fast-check'].update(cron=None),
     'liberty user script fast-check: cron is none, want */10 * * * *'),
    ('redemption', lambda v: v['user_scripts']['Restart Services'].update(sha256='x'),
     'redemption user script Restart Services: content differs from ' + SRC),
])
def test_each_difference_is_one_line(host, change, line):
    live = _live(host)
    change(live)
    assert _report(host, live) == [line]

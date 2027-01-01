"""files/docker/check_image_updates.py (remediation #18, #28).

A pin whose upstream tags have a different number of version components used to be reported as
`newer: false` ("up to date"): `26.8.1` never saw `27.0`, and `mosquitto:2` never saw a `3.0.1`. Tags are now
compared on the pin's own precision, and a pin with no comparable upstream tag at all is an error, never
"up to date". Registry access (skopeo) is faked: nothing here talks to a registry or to docker.
"""
import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('check_image_updates', ROOT / 'files' / 'docker' / 'check_image_updates.py')
ciu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ciu)

ARGS = SimpleNamespace(skopeo_image='skopeo', timeout=5)


def _check(image, tags, monkeypatch):
    monkeypatch.setattr(ciu, 'skopeo_tags', lambda repo, img, timeout: list(tags))
    return ciu.check_container('c', image, ARGS)


@pytest.mark.parametrize('tag,expected', [
    ('2', ((2,), '')),
    ('v1.2.3', ((1, 2, 3), '')),
    ('16-alpine', ((16,), '-alpine')),
    ('16.3-alpine', ((16, 3), '-alpine')),
    ('latest', None),
    ('preview-OIDC', None),
])
def test_parse_version(tag, expected):
    assert ciu.parse_version(tag) == expected


@pytest.mark.parametrize('image,expected', [
    ('eclipse-mosquitto:2', ('eclipse-mosquitto', '2')),
    ('ghcr.io/org/app:1.2.3', ('ghcr.io/org/app', '1.2.3')),
    ('registry.local:5000/app:1.0', ('registry.local:5000/app', '1.0')),
    ('registry.local:5000/app', ('registry.local:5000/app', '')),
    ('app@sha256:abc', ('app', '')),
    ('app', ('app', '')),
])
def test_split_ref(image, expected):
    assert ciu.split_ref(image) == expected


@pytest.mark.parametrize('current,tags,latest,newer', [
    # The register's two reproductions: a candidate of another shape was skipped.
    ('26.8.1', ['26.8.1', '26.9.0', '27.0'], '27.0', True),
    ('2', ['2', '2.0', '2.0.18', '2.0.20', '2.1', '3.0.1'], '3.0.1', True),
    # A major-line pointer still ignores releases inside its own line (postgres:16-alpine, mosquitto:2).
    ('16-alpine', ['16-alpine', '16.4-alpine', '16.4', '17'], '16-alpine', False),
    ('2', ['2', '2.0.20', '2.1'], '2', False),
    # Same shape, as before.
    ('16-alpine', ['16-alpine', '17-alpine', '18-alpine-rc1'], '17-alpine', True),
    ('1.2.3', ['1.2.3', '1.2.4', '1.3.0-rc1', 'latest'], '1.2.4', True),
    # A shorter tag at the same point is not newer: 26 = 26.0.0 < 26.8.1.
    ('26.8.1', ['26', '26.8', '26.8.1'], '26.8.1', False),
    # The same-shape tag is reported when two tags tie on the pin's precision.
    ('2', ['2', '3', '3.0.1'], '3', True),
])
def test_compare_across_shapes(current, tags, latest, newer, monkeypatch):
    r = _check(f'repo/app:{current}', tags, monkeypatch)
    assert (r['latest'], r['newer'], r['error']) == (latest, newer, None)


@pytest.mark.parametrize('tags', [
    [],                                   # the registry lists nothing
    ['latest', 'nightly'],                # only rolling tags
    ['2.0-rc1', '3-beta'],                # only pre-releases
    ['16', '17'],                         # other suffix family only (pin is -alpine below)
])
def test_no_comparable_tag_is_an_error(tags, monkeypatch):
    current = '16-alpine' if tags == ['16', '17'] else '2'
    r = _check(f'repo/app:{current}', tags, monkeypatch)
    assert r['newer'] is False
    assert r['latest'] == current
    assert r['error'] == 'no comparable tag in this version family'


def test_registry_failure_is_an_error(monkeypatch):
    def boom(repo, img, timeout):
        raise subprocess.TimeoutExpired('skopeo', timeout)
    monkeypatch.setattr(ciu, 'skopeo_tags', boom)
    r = ciu.check_container('c', 'repo/app:1.0', ARGS)
    assert (r['newer'], r['error']) == (False, 'skopeo timeout')


@pytest.mark.parametrize('image', ['repo/app:latest', 'repo/app', 'repo/app:preview-OIDC'])
def test_rolling_and_word_tags_are_skipped(image, monkeypatch):
    assert _check(image, ['1.0'], monkeypatch) is None


def test_skopeo_tags_parses_and_raises(monkeypatch):
    def fake_run(cmd, **kw):
        assert cmd[:3] == ['docker', 'run', '--rm']
        if cmd[-1].endswith('/bad'):
            return SimpleNamespace(returncode=1, stdout='', stderr='line1\nunauthorized')
        return SimpleNamespace(returncode=0, stdout=json.dumps({'Tags': ['1.0', '1.1']}), stderr='')
    monkeypatch.setattr(ciu.subprocess, 'run', fake_run)
    assert ciu.skopeo_tags('docker.io/x/good', 'skopeo', 5) == ['1.0', '1.1']
    with pytest.raises(RuntimeError, match='^unauthorized$'):
        ciu.skopeo_tags('docker.io/x/bad', 'skopeo', 5)


REPORT = yaml.safe_load((ROOT / 'tasks' / 'health' / 'report_image_updates.yaml').read_text())


def _report_task(name):
    for task in REPORT:
        for t in [task, *task.get('block', [])]:
            if t.get('name') == name:
                return t
    raise KeyError(name)


def test_error_rows_are_shown_and_not_upserted():
    """An error row is unknown: listed in the run log, never written to image_updates as 'not available'."""
    rows = [{'hostname': 'h', 'container': 'ok', 'current': '1', 'latest': '2', 'newer': True, 'error': None},
            {'hostname': 'h', 'container': 'bad', 'current': '2', 'latest': '2', 'newer': False,
             'error': 'no comparable tag in this version family'}]
    env = jinja2.Environment()

    def loop_of(name):
        expr = _report_task(name)['loop'].strip()
        assert expr.endswith('| list }}')
        rendered = env.from_string(expr[:-2] + '| tojson }}').render(_image_updates=rows)
        return [r['container'] for r in json.loads(rendered)]

    assert loop_of('Upsert image-update state') == ['ok']
    assert loop_of('Show image-update checks that could not compare') == ['bad']


def test_main_reports_docker_ps_failure(monkeypatch, capsys):
    monkeypatch.setattr(ciu, 'running_containers', lambda: ([], 'docker ps exit 1: permission denied'))
    monkeypatch.setattr('sys.argv', ['check_image_updates.py'])
    ciu.main()
    assert json.loads(capsys.readouterr().out) == {'results': [], 'error': 'docker ps exit 1: permission denied'}


def test_main_excludes_and_reports(monkeypatch, capsys):
    monkeypatch.setattr(ciu, 'running_containers',
                        lambda: ([('mqtt', 'eclipse-mosquitto:2'), ('db', 'postgres:16-alpine'),
                                  ('web', 'nginx:latest')], None))
    monkeypatch.setattr(ciu, 'skopeo_tags', lambda repo, img, timeout: ['2', '2.0.20', '3.0.1'])
    monkeypatch.setattr('sys.argv', ['check_image_updates.py', '--exclude', 'postgres'])
    ciu.main()
    out = json.loads(capsys.readouterr().out)
    assert out == {'results': [{'container': 'mqtt', 'repo': 'eclipse-mosquitto', 'current': '2',
                                'latest': '3.0.1', 'newer': True, 'error': None}]}


SERVER = ['26.12.0', '27.1.0']


@pytest.mark.parametrize('wrapper,latest,newer', [
    (['26.12.0', '26.12.1'], '26.12.0', False),             # each has a newer one, but not the same: nothing to do yet
    (['26.12.0', '26.12.1', '27.1.0'], '27.1.0', True),     # now both have it
])
def test_a_same_version_pair_is_one_item_once_both_have_the_version(wrapper, latest, newer, monkeypatch, capsys):
    monkeypatch.setattr(ciu, 'running_containers',
                        lambda: ([('api', 'x/api:26.12.0'), ('server', 'x/server:26.12.0')], None))
    monkeypatch.setattr(ciu, 'skopeo_tags', lambda repo, img, timeout: SERVER if repo == 'x/server' else wrapper)
    monkeypatch.setattr('sys.argv', ['check_image_updates.py', '--same-version', 'api=server'])
    ciu.main()
    rows = {r['container']: r for r in json.loads(capsys.readouterr().out)['results']}
    assert (rows['server']['latest'], rows['server']['newer']) == (latest, newer)
    assert rows['server']['repo'] == 'x/server + x/api'
    assert (rows['api']['latest'], rows['api']['newer'], rows['api']['error']) == ('26.12.0', False, None)


def test_a_follower_whose_leader_does_not_run_here_is_checked_alone(monkeypatch, capsys):
    monkeypatch.setattr(ciu, 'running_containers', lambda: ([('api', 'x/api:26.12.0')], None))
    monkeypatch.setattr(ciu, 'skopeo_tags', lambda repo, img, timeout: ['26.12.0', '26.12.1'])
    monkeypatch.setattr('sys.argv', ['check_image_updates.py', '--same-version', 'api=server'])
    ciu.main()
    (row,) = json.loads(capsys.readouterr().out)['results']
    assert (row['latest'], row['newer']) == ('26.12.1', True)

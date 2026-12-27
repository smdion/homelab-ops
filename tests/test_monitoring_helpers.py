"""The monitoring helpers that had no tests (remediation #28): expected_containers (health CHECK 14), amp_feed (the
Homepage Games tiles) and beszel_quiet (quiet windows around planned reboots). No network: the API calls are stubbed."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

FILES = Path(__file__).resolve().parents[1] / 'files'


def _load(path):
    name = path.rsplit('/', 1)[-1]
    spec = importlib.util.spec_from_file_location(name + '_under_test', FILES / (path + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- expected_containers ---------------------------------------------------------------------------------------------

ec = _load('docker/expected_containers')


def _problems(**host):
    return {p['container']: p['problem'] for p in ec.problems_for(host)}


def test_compose_services_that_restart_must_run():
    stacks = {'media': {'name': 'media', 'services': {
        'plex': {'restart': 'unless-stopped', 'container_name': 'Plex'},
        'web': {'restart': 'always'},                      # no container_name: compose names it media-web-1
        'job': {'restart': 'no'}, 'once': {}}},
        'broken': None}                                    # docker compose config failed: nothing to compare
    ps = [{'Names': 'plex', 'State': 'running'}, {'Names': 'media-web-1', 'State': 'exited'}]
    assert _problems(stacks=stacks, ps=ps) == {'media-web-1': 'exited'}
    assert _problems(stacks=stacks, ps=[]) == {'Plex': 'missing', 'media-web-1': 'missing'}


def test_declared_and_restarting_containers_must_run():
    ps = [{'Names': 'Sonarr', 'State': 'running'}, {'Names': 'old', 'State': 'exited'},
          {'Names': 'tool', 'State': 'exited'}]
    assert _problems(declared=['sonarr', 'radarr'], ps=ps, restart={'old': 'always', 'tool': 'no'}) == {
        'radarr': 'missing', 'old': 'exited'}


def test_excluded_containers_are_never_reported():
    assert _problems(declared=['Plex', 'radarr'], ps=[], exclude=['plex']) == {'radarr': 'missing'}


# --- amp_feed --------------------------------------------------------------------------------------------------------

@pytest.fixture
def amp(monkeypatch, tmp_path):
    for key, value in {'AMP_URL': 'http://amp/', 'AMP_USERNAME': 'u', 'AMP_PASSWORD': 'p',
                       'OUT': str(tmp_path / 'amp.json')}.items():
        monkeypatch.setenv(key, value)
    return _load('amp/amp_feed')


def _instance(name, running=True, state=20, game='Valheim', friendly=None):
    return {'InstanceName': name, 'InstanceID': 'id-' + name, 'FriendlyName': friendly or name, 'Running': running,
            'AppState': state, 'Module': 'GenericModule', 'DeploymentArgs': {'GenericModule.App.DisplayName': game},
            'Metrics': {'Active Users': {'RawValue': 2, 'MaxValue': 10}, 'CPU Usage': {'Percent': 5},
                        'Memory Usage': {'RawValue': 2048, 'MaxValue': 4096}}}


def test_amp_snapshot_and_summary(monkeypatch, amp):
    instances = [_instance('A', friendly='Viking'), _instance('B', running=False), _instance('C', state=5),
                 {'Module': 'ADS', 'InstanceName': 'panel'}]
    monkeypatch.setattr(amp, 'call', lambda *a: [{'AvailableInstances': instances}])
    monkeypatch.setattr(amp, 'who_online', lambda i: ['zoe', 'Ann'] if i == 'id-A' else ['?'])
    snap = amp.snapshot('s')
    assert list(snap) == ['A', 'B', 'C']                                       # the panel itself is left out
    assert (snap['A']['status'], snap['A']['online'], snap['A']['players']) == ('Running', True, '2 / 10')
    assert (snap['B']['status'], snap['B']['memory'], snap['B']['who']) == ('Offline', '–', '–')
    assert (snap['C']['status'], snap['C']['online']) == ('Starting', False)
    card = amp.summary(snap, '2d 1h')
    assert (card['running'], card['players'], card['memory'], card['who']) == ('2 / 3', '4', '4.0 GB', 'Ann, zoe')
    assert [p['player'] for p in card['online_list']] == ['Ann', 'zoe']        # an unreadable list ('?') is no player
    assert card['online_list'][0]['where'] == 'Viking\nValheim'


def test_amp_expired_session_is_not_an_empty_panel(monkeypatch, amp):
    monkeypatch.setattr(amp, 'call', lambda *a: {'Title': 'Unauthorized Access'})
    assert amp.snapshot('s') is None


def test_amp_nobody_online_has_a_placeholder_row(amp):
    assert amp.summary({}, '–')['online_list'][0]['player'] == 'Nobody online'


def test_amp_player_list_logs_in_again_once(monkeypatch, amp):
    calls = []

    def fake(_instance_id, endpoint, _body):
        calls.append(endpoint)
        if endpoint == 'Core/Login':
            return {'success': True, 'sessionID': 'new'}
        return {'Title': 'Unauthorized Access'} if calls.count('Core/GetUserList') == 1 else {'1': 'bob', '2': 'Al'}

    amp._instance_sessions['x'] = 'expired'
    monkeypatch.setattr(amp, '_instance_call', fake)
    assert amp.who_online('x') == ['Al', 'bob']
    assert calls == ['Core/GetUserList', 'Core/Login', 'Core/GetUserList']


@pytest.mark.parametrize('raw,shown', [('2:13:05:09', '2d 13h'), ('0:03:07:00', '3h 7m'), ('', '–'), (None, '–')])
def test_amp_uptime(monkeypatch, amp, raw, shown):
    monkeypatch.setattr(amp, 'call', lambda *a: {'Uptime': raw})
    assert amp.uptime('s') == shown


def test_amp_write_replaces_the_file_whole(amp, tmp_path):
    amp.write({}, error='panel down')
    doc = json.loads((tmp_path / 'amp.json').read_text())
    assert (doc['error'], doc['instances']) == ('panel down', {})
    assert [p.name for p in tmp_path.iterdir()] == ['amp.json']


# --- beszel_quiet ----------------------------------------------------------------------------------------------------

class FakeHub:
    """Records every call; `windows` are the open windows the GET returns."""
    windows, fail, calls = [], False, []

    def __init__(self, url):
        type(self).calls = []

    def login(self, user, password):
        return 'me'

    def list(self, collection):
        if collection == 'network_monitors':
            return [{'id': 'm1', 'system': 's1', 'protocol': 'tcp', 'target': '10.0.0.11', 'port': 25, 'enabled': True},
                    {'id': 'm2', 'system': 's1', 'protocol': 'icmp', 'target': '1.1.1.1', 'port': 0, 'enabled': True},
                    {'id': 'm3', 'system': 's2', 'protocol': 'http', 'target': 'https://x/', 'enabled': False}]
        return [{'id': 's1', 'name': 'Core', 'host': '10.0.0.10'}, {'id': 's2', 'name': 'Apps', 'host': '10.0.0.11'}]

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.fail:
            return 500, {}
        return {'POST': (200, {}), 'PATCH': (200, {}), 'GET': (200, {'items': self.windows}), 'DELETE': (204, None)}[method]


@pytest.fixture
def quiet(monkeypatch):
    module = _load('beszel/beszel_quiet')
    monkeypatch.setattr(module, 'Hub', FakeHub)
    monkeypatch.setattr(FakeHub, 'windows', [])
    monkeypatch.setattr(FakeHub, 'fail', False)
    monkeypatch.setenv('BESZEL_USER', 'u')
    monkeypatch.setenv('BESZEL_PASSWORD', 'p')

    def run(*args):
        monkeypatch.setattr(sys, 'argv', ['beszel_quiet.py', '--hub-url', 'http://hub', *args])
        return module.main(), FakeHub.calls
    return run


def test_quiet_open_is_a_one_time_window_for_known_systems_only(quiet):
    rc, calls = quiet('--action', 'open', '--minutes', '30', '--address', '10.0.0.10', '--address', '10.9.9.9')
    assert rc == 0 and len(calls) == 1                                        # the unknown address is skipped
    _, _, body = calls[0]
    assert (body['system'], body['user'], body['type']) == ('s1', 'me', 'one-time')
    assert body['start'] < body['end'] and body['end'].endswith('.000Z')


def test_quiet_close_deletes_only_its_own_windows(quiet, monkeypatch):
    monkeypatch.setattr(FakeHub, 'windows', [{'id': 'w1'}, {'id': 'w2'}])
    rc, calls = quiet('--action', 'close', '--address', '10.0.0.11')
    assert rc == 0
    assert [c[1].rsplit('/', 1)[1] for c in calls if c[0] == 'DELETE'] == ['w1', 'w2']
    for part in ("system%3D%27s2%27", "user%3D%27me%27", "type%3D%27one-time%27"):    # the filter the hub applies
        assert part in calls[0][1]


PROBES = json.dumps([{'address': '10.0.0.10', 'protocol': 'tcp', 'target': '10.0.0.11', 'port': 25},
                     {'address': '10.0.0.11', 'protocol': 'http', 'target': 'https://x/', 'port': 0},
                     {'address': '10.9.9.9', 'protocol': 'icmp', 'target': '1.1.1.1', 'port': 0}])


def test_quiet_pauses_and_resumes_only_the_named_monitors(quiet):
    path = '/api/collections/network_monitors/records/'
    # m3 is paused already, 10.9.9.9 is no system, m2 was not asked for; no quiet window without --address
    assert quiet('--action', 'open', '--monitors', PROBES) == (0, [('PATCH', path + 'm1', {'enabled': False})])
    assert quiet('--action', 'close', '--monitors', PROBES) == (0, [('PATCH', path + 'm3', {'enabled': True})])


def test_quiet_hub_error_is_an_error(quiet, monkeypatch):
    monkeypatch.setattr(FakeHub, 'fail', True)
    assert quiet('--action', 'open', '--monitors', PROBES)[0] == 1
    assert quiet('--action', 'open', '--address', '10.0.0.10')[0] == 1
    assert quiet('--action', 'close', '--address', '10.0.0.10')[0] == 1

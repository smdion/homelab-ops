"""tasks/media/seerr_strip_tags.yaml: the one procedure maintain_seerr_tags.yaml runs for Sonarr and for Radarr.

The real task file runs in ansible-playbook against a fake Sonarr and a fake Radarr (one local HTTP server). The tests
check which items get the seerr tag removed (the PUT bodies the fake receives), that other tags are kept, that check
mode changes nothing, and that an app without the tag is left alone.
"""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TASK_FILE = ROOT / 'tasks' / 'media' / 'seerr_strip_tags.yaml'
PAST = '2020-01-01T00:00:00Z'
FUTURE = '2999-01-01T00:00:00Z'


def _ep(aired, has_file, monitored=True):
    ep = {'monitored': monitored, 'hasFile': has_file}
    if aired is not None:
        ep['airDateUtc'] = aired
    return ep


def _world(sonarr_tags=None, radarr_tags=None):
    """Fake API state: tag lists, items and Sonarr episodes per series id."""
    return {
        'sonarr': {
            'tag': sonarr_tags if sonarr_tags is not None else [{'id': 1, 'label': 'other'}, {'id': 7, 'label': 'seerr'}],
            'series': [
                {'id': 10, 'title': 'Done Show', 'tags': [7, 1]},
                {'id': 11, 'title': 'Missing Aired', 'tags': [7]},
                {'id': 12, 'title': 'Only Future Missing', 'tags': [7]},
                {'id': 13, 'title': 'Unmonitored Missing', 'tags': [7]},
                {'id': 14, 'title': 'Not Tagged', 'tags': [1]},
                {'id': 15, 'title': 'No Air Date Missing', 'tags': [7]},
            ],
            'episodes': {
                10: [_ep(PAST, True), _ep(PAST, True)],
                11: [_ep(PAST, True), _ep(PAST, False)],
                12: [_ep(PAST, True), _ep(FUTURE, False)],
                13: [_ep(PAST, True), _ep(PAST, False, monitored=False)],
                14: [_ep(PAST, False)],
                15: [_ep(None, False)],
            },
        },
        'radarr': {
            'tag': radarr_tags if radarr_tags is not None else [{'id': 3, 'label': 'seerr'}],
            'movie': [
                {'id': 20, 'title': 'Have File', 'tags': [3, 5], 'hasFile': True},
                {'id': 21, 'title': 'No File', 'tags': [3], 'hasFile': False},
                {'id': 22, 'title': 'Untagged File', 'tags': [5], 'hasFile': True},
            ],
        },
    }


@pytest.fixture
def api():
    state = {'world': _world(), 'puts': []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body, code=200):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path, _, query = self.path.partition('?')
            app, _, rest = path.strip('/').partition('/api/v3/')
            world = state['world'][app]
            if self.headers.get('X-Api-Key') != f'{app}-key':
                return self._send({'error': 'unauthorized'}, 401)
            if rest == 'episode':
                return self._send(world['episodes'][int(query.split('=')[1])])
            return self._send(world[rest])

        def do_PUT(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            state['puts'].append((self.path, body))
            self._send(body, 202)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state['port'] = server.server_address[1]
    yield state
    server.shutdown()


def _run(tmp_path, api, check=False):
    base = f"http://127.0.0.1:{api['port']}"
    play = [{
        'hosts': 'localhost', 'gather_facts': True, 'gather_subset': ['!all', 'date_time'],
        'vars': {
            '_no_log': False, '_seerr_tag_label': 'seerr', '_stripped': [],
            '_seerr_apps': [
                {'name': 'Sonarr', 'base': f'{base}/sonarr/api/v3', 'api_key': 'sonarr-key', 'resource': 'series'},
                {'name': 'Radarr', 'base': f'{base}/radarr/api/v3', 'api_key': 'radarr-key', 'resource': 'movie'},
            ],
        },
        'tasks': [
            {'ansible.builtin.include_tasks': str(TASK_FILE), 'loop': '{{ _seerr_apps }}',
             'loop_control': {'loop_var': '_arr'}},
            {'ansible.builtin.copy': {'content': '{{ _stripped | to_json }}', 'dest': str(tmp_path / 'stripped.json')},
             'check_mode': False},
        ],
    }]
    pb = tmp_path / 'play.yaml'
    pb.write_text(yaml.safe_dump(play))
    cmd = ['ansible-playbook', '-i', 'localhost,', '-c', 'local', str(pb)] + (['--check'] if check else [])
    res = subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT, timeout=180)
    assert res.returncode == 0, res.stdout + res.stderr
    return res, json.loads((tmp_path / 'stripped.json').read_text())


def test_strips_only_delivered_items_and_keeps_other_tags(tmp_path, api):
    _, stripped = _run(tmp_path, api)
    puts = {path: body for path, body in api['puts']}
    assert set(puts) == {
        '/sonarr/api/v3/series/10',  # every aired episode has a file
        '/sonarr/api/v3/series/12',  # only a future episode is missing
        '/sonarr/api/v3/series/13',  # the missing aired episode is unmonitored
        '/sonarr/api/v3/series/15',  # the missing episode has no air date
        '/radarr/api/v3/movie/20',   # has its file
    }
    assert puts['/sonarr/api/v3/series/10']['tags'] == [1]
    assert puts['/radarr/api/v3/movie/20']['tags'] == [5]
    assert puts['/radarr/api/v3/movie/20']['title'] == 'Have File'  # the whole item is sent back
    assert [s['name'] for s in stripped] == [
        'Done Show', 'Only Future Missing', 'Unmonitored Missing', 'No Air Date Missing', 'Have File']
    assert stripped[0]['value'] == 'Sonarr — fully delivered'
    assert stripped[-1]['value'] == 'Radarr — fully delivered'


def test_check_mode_changes_nothing_and_previews(tmp_path, api):
    res, stripped = _run(tmp_path, api, check=True)
    assert api['puts'] == []
    assert stripped == []
    assert 'Done Show' in res.stdout and 'Have File' in res.stdout
    assert 'Missing Aired' not in res.stdout.split('dry-run preview')[1].split('TASK')[0]


def test_app_without_the_tag_is_skipped_and_the_other_still_runs(tmp_path, api):
    api['world'] = _world(sonarr_tags=[{'id': 1, 'label': 'other'}])
    _, stripped = _run(tmp_path, api)
    assert [path for path, _ in api['puts']] == ['/radarr/api/v3/movie/20']
    assert [s['name'] for s in stripped] == ['Have File']


def test_second_app_does_not_reuse_the_first_apps_results(tmp_path, api):
    api['world'] = _world(radarr_tags=[])
    _, stripped = _run(tmp_path, api)
    assert all(path.startswith('/sonarr/') for path, _ in api['puts'])
    assert all(s['value'].startswith('Sonarr') for s in stripped)

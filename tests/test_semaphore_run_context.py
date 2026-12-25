"""The Semaphore run context (plan B8, logic review LR-S4, remediation #7).

group_vars/all/00_main.yaml derives _semaphore_task_id and _is_semaphore from the semaphore_vars extra var Semaphore
passes every run. tasks/common/resolve_semaphore_task.yaml builds the task URL from that id and asks the API for the
project's newest task only when there is no id (a run from a shell). Here the real file runs in ansible-playbook
against a fake Semaphore API that counts its requests.
"""

import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def api():
    state = {'requests': [], 'up': True}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            state['requests'].append(self.path)
            if not state['up']:
                self.send_response(503)
                self.end_headers()
                return
            data = json.dumps([{'id': 777}]).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state['port'] = server.server_address[1]
    yield state
    server.shutdown()


def _run(tmp_path, api, extra=None):
    group_vars = yaml.safe_load((ROOT / 'group_vars' / 'all' / '00_main.yaml').read_text())
    play = [{
        'hosts': 'localhost', 'gather_facts': False,
        'vars': {
            '_no_log': False, '_semaphore_task_id': group_vars['_semaphore_task_id'],
            '_is_semaphore': group_vars['_is_semaphore'],
            'vault_semaphore_host_url': f"http://127.0.0.1:{api['port']}/",
            'vault_semaphore_api_token': 'token', 'vault_semaphore_controller_hostname': 'semaphore',
            'vault_domain_ext': 'example.test',
        },
        'tasks': [
            {'ansible.builtin.include_tasks': str(ROOT / 'tasks' / 'common' / 'resolve_semaphore_task.yaml')},
            {'ansible.builtin.copy': {
                'content': "{{ {'url': _semaphore_task_url | default(''), 'is_semaphore': _is_semaphore} | to_json }}",
                'dest': str(tmp_path / 'out.json')}},
        ],
    }]
    pb = tmp_path / 'play.yaml'
    pb.write_text(yaml.safe_dump(play))
    cmd = ['ansible-playbook', '-i', 'localhost,', '-c', 'local', str(pb)]
    if extra is not None:
        cmd += ['-e', json.dumps(extra)]
    res = subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT, timeout=180)
    assert res.returncode == 0, res.stdout + res.stderr
    return json.loads((tmp_path / 'out.json').read_text())


def test_semaphore_run_uses_its_own_task_id_without_asking_the_api(tmp_path, api):
    out = _run(tmp_path, api, {'semaphore_vars': {'task_details': {'id': 4242, 'username': 'admin'}}})
    assert out == {'url': 'https://semaphore.example.test/api/project/1/tasks/4242/raw_output', 'is_semaphore': True}
    assert api['requests'] == []


def test_hand_run_falls_back_to_the_api(tmp_path, api):
    out = _run(tmp_path, api)
    assert out == {'url': 'https://semaphore.example.test/api/project/1/tasks/777/raw_output', 'is_semaphore': False}
    assert api['requests'] == ['/api/project/1/tasks/last?count=1']


def test_hand_run_with_the_api_down_sets_no_url_and_does_not_fail(tmp_path, api):
    api['up'] = False
    assert _run(tmp_path, api) == {'url': '', 'is_semaphore': False}


@pytest.mark.parametrize('extra', [{'semaphore_vars': {}}, {'semaphore_vars': {'task_details': {}}}])
def test_semaphore_vars_without_an_id_is_not_a_semaphore_run(tmp_path, api, extra):
    out = _run(tmp_path, api, extra)
    assert out['is_semaphore'] is False
    assert out['url'].endswith('/tasks/777/raw_output')

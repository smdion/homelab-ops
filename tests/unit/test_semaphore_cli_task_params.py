"""scripts/semaphore_cli.py `task run` sends the Ansible run options where Semaphore reads them.

Semaphore 2.10+ takes dry_run, diff, debug and limit from the task's "params" object and silently ignores them at the
top level. Until 2026-12-24 the CLI sent them top-level, so every `--dry-run` ran for real. A fake API records each
request body; when it answers without check mode, the CLI must stop the task and fail.
"""

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / 'scripts' / 'semaphore_cli.py'


def _server(echo_params):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
            payload = json.loads(body) if body else None
            seen.append((self.path, payload))
            task = {'id': 42, 'status': 'waiting'}
            if echo_params and isinstance(payload, dict):
                task['params'] = payload.get('params', {})
                task['git_branch'] = payload.get('git_branch')
            data = json.dumps(task).encode()
            self.send_response(201)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f'http://127.0.0.1:{srv.server_address[1]}', seen


@pytest.fixture
def api(request):
    srv, url, seen = _server(getattr(request, 'param', True))
    yield url, seen
    srv.shutdown()
    srv.server_close()


def _cli(tmp_path, url, *argv):
    conf = tmp_path / 'semaphore.conf'
    conf.write_text(f'[semaphore]\nurl = {url}\ntoken = test-token\n')
    return subprocess.run([sys.executable, str(CLI), '--config', str(conf), '--format', 'json', *argv],
                          capture_output=True, text=True, timeout=30)


def test_run_options_go_in_params_not_top_level(tmp_path, api):
    url, seen = api
    r = _cli(tmp_path, url, 'task', 'run', '90', '--dry-run', '--diff', '--debug', '--limit', 'core, apps',
             '--extra-args', '["-e","role=core"]', '--message', 'm')
    assert r.returncode == 0, r.stderr
    (path, payload), = seen
    assert path == '/api/project/1/tasks'
    assert payload['params'] == {'dry_run': True, 'diff': True, 'debug': True, 'limit': ['core', 'apps']}
    for key in ('dry_run', 'diff', 'debug', 'limit'):
        assert key not in payload
    assert payload['arguments'] == '["-e","role=core"]' and payload['template_id'] == 90


def test_plain_run_sends_no_params(tmp_path, api):
    url, seen = api
    r = _cli(tmp_path, url, 'task', 'run', '90')
    assert r.returncode == 0, r.stderr
    (_, payload), = seen
    assert 'params' not in payload and 'git_branch' not in payload


def test_branch_is_sent_as_git_branch(tmp_path, api):
    url, seen = api
    r = _cli(tmp_path, url, 'task', 'run', '128', '--branch', 'plan/x')
    assert r.returncode == 0, r.stderr
    (_, payload), = seen
    assert payload['git_branch'] == 'plan/x'


@pytest.mark.parametrize('api', [False], indirect=True)
def test_branch_dropped_by_server_stops_the_task(tmp_path, api):
    """Otherwise a test of unmerged code would run main and look fine."""
    url, seen = api
    r = _cli(tmp_path, url, 'task', 'run', '128', '--branch', 'plan/x', '--wait')
    assert r.returncode == 3 and "not 'plan/x'" in r.stderr
    assert [p for p, _ in seen] == ['/api/project/1/tasks', '/api/project/1/tasks/42/stop']
    assert seen[1][1] == {'force': False}      # Semaphore refuses a stop without a body, and the task runs on


def test_task_stop_sends_a_body(tmp_path, api):
    url, seen = api
    assert _cli(tmp_path, url, 'task', 'stop', '42').returncode == 0
    assert seen == [('/api/project/1/tasks/42/stop', {'force': False})]


@pytest.mark.parametrize('api', [False], indirect=True)
def test_check_mode_dropped_by_server_stops_the_task(tmp_path, api):
    url, seen = api
    r = _cli(tmp_path, url, 'task', 'run', '90', '--dry-run', '--wait')
    assert r.returncode == 3
    assert 'without check mode' in r.stderr and 'stop requested' in r.stderr
    assert [p for p, _ in seen] == ['/api/project/1/tasks', '/api/project/1/tasks/42/stop']
    assert seen[1][1] == {'force': False}

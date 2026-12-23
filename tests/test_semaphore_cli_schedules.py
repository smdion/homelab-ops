"""scripts/semaphore_cli.py refuses hand-written schedule writes (plan B3, remediation #24).

Schedules are IaC (vars/configs/semaphore_templates.yaml + template 143). The CLI keeps `schedule list/get` and refuses
`create`, `update` and `delete` before any request is sent: a fake API records every request and must see none.
"""

import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'scripts' / 'semaphore_cli.py'


@pytest.fixture
def fake_api():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _any(self):
            seen.append((self.command, self.path))
            data = b'[]'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = _any

    srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{srv.server_address[1]}', seen
    srv.shutdown()
    srv.server_close()


def _cli(tmp_path, url, *argv):
    conf = tmp_path / 'semaphore.conf'
    conf.write_text(f'[semaphore]\nurl = {url}\ntoken = test-token\n')
    return subprocess.run([sys.executable, str(CLI), '--config', str(conf), *argv],
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize('argv', [
    ['schedule', 'create', '--template-id', '5', '--cron', '0 1 * * *', '--name', 'x'],
    ['schedule', 'update', '7', '--inactive'],
    ['schedule', 'delete', '7', '--confirm'],
])
def test_schedule_writes_are_refused_before_any_request(tmp_path, fake_api, argv):
    url, seen = fake_api
    r = _cli(tmp_path, url, *argv)
    assert r.returncode == 1
    assert f'schedule {argv[1]} is not allowed from the CLI' in r.stderr
    assert 'vars/configs/semaphore_templates.yaml' in r.stderr and 'template 143' in r.stderr
    assert seen == []


def test_schedule_list_still_works(tmp_path, fake_api):
    url, seen = fake_api
    r = _cli(tmp_path, url, '--format', 'json', 'schedule', 'list')
    assert r.returncode == 0, r.stderr
    assert [m for m, _ in seen] == ['GET']

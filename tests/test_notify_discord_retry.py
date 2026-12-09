"""The Discord send in tasks/common/notify.yaml retries a failed post and never fails the play.

Runs the real task file with ansible-playbook against a local HTTP server; nothing is sent to Discord.
community.general.discord hard-codes the Discord API host, so the test puts a copy of the installed module, with
only that host swapped for the local server, in a shadow collection path ahead of the real one. The task file, its
retries/until/failed_when and the module's own status handling (204 = success, anything else =
fail_json with http_code) are exactly what production runs.

Each case takes up to 15 s: the task waits its real 5 s delay between attempts.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NOTIFY = ROOT / 'tasks' / 'common' / 'notify.yaml'
# The module's hard-coded webhook base URL (https://<Discord API host>/api/webhooks/).
DISCORD_URL = re.compile(r'https://[A-Za-z0-9.-]+/api/webhooks/')


def _tool(name):
    local = Path(sys.executable).parent / name
    return str(local) if local.exists() else shutil.which(name)


def _discord_module_source():
    """Path of the installed community.general discord module (the one a template run would load)."""
    galaxy = _tool('ansible-galaxy')
    if not galaxy:
        return None
    out = subprocess.run([galaxy, 'collection', 'list', 'community.general', '--format', 'json'],
                         capture_output=True, text=True, check=False).stdout
    try:
        listing = json.loads(out)
    except ValueError:
        return None
    for base in listing:
        module = Path(base) / 'community' / 'general' / 'plugins' / 'modules' / 'discord.py'
        if module.exists():
            return module
    return None


class _Server:
    """Answers each webhook POST with the next scripted status (the last one repeats; 0 = close the connection
    without an answer) and counts the posts."""

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.posts = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length', 0))
                server.posts.append(json.loads(self.rfile.read(length) or b'{}'))
                status = server.statuses[min(len(server.posts), len(server.statuses)) - 1]
                if status == 0:                 # drop the connection: the module reports http_code -1
                    self.close_connection = True
                    return
                body = b'' if status == 204 else json.dumps(
                    {'message': 'You are being rate limited.', 'retry_after': 0.5, 'global': False}
                    if status == 429 else {'message': 'error'}).encode()
                self.send_response(status)
                if body:
                    self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = 'http://127.0.0.1:%d/api/webhooks/' % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def run_notify(tmp_path, statuses, notify_file=NOTIFY):
    """Run notify_file once against a server answering `statuses`; return (rc, output, posts)."""
    source = _discord_module_source()
    playbook_bin = _tool('ansible-playbook')
    if not source or not playbook_bin:
        pytest.skip('ansible-playbook or community.general not installed')
    server = _Server(statuses)
    try:
        shadow = tmp_path / 'collections'
        modules = shadow / 'ansible_collections' / 'community' / 'general' / 'plugins' / 'modules'
        modules.mkdir(parents=True)
        code = source.read_text()
        patched, count = DISCORD_URL.subn(server.url, code)
        assert count == 2, 'discord module webhook URL changed shape (%d matches); update this test' % count
        (modules / 'discord.py').write_text(patched)

        playbook = tmp_path / 'play.yaml'
        playbook.write_text(json.dumps([{
            'name': 'notify retry test',
            'hosts': 'localhost',
            'connection': 'local',
            'gather_facts': False,
            'vars': {
                'ansible_python_interpreter': sys.executable,
                '_no_log': False,
                'vault_discord_webhook_id': '123',
                'vault_discord_webhook_token': 'test-token',
                'discord_icon_default': 'http://127.0.0.1/icon.png',
                'discord_thumbnail_default': 'http://127.0.0.1/thumb.png',
            },
            'tasks': [
                {'name': 'Send the alert', 'ansible.builtin.include_tasks': str(notify_file), 'vars': {
                    'discord_name': 'Test', 'discord_operation': 'Retry', 'discord_status': 'failed',
                    'discord_color': 15158332, 'discord_timestamp': '2026-01-01T00:00:00Z'}},
                {'name': 'Play continued', 'ansible.builtin.debug': {
                    'msg': 'PLAY_CONTINUED attempts={{ _discord_result.attempts | default(1) }}'
                           ' http_code={{ _discord_result.http_code | default("none") }}'}},
            ],
        }]))
        env = dict(os.environ,
                   ANSIBLE_COLLECTIONS_PATH=os.pathsep.join(
                       [str(shadow), str(source.parents[5])]),
                   ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
                   ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false')
        env.pop('ANSIBLE_CONFIG', None)
        proc = subprocess.run([playbook_bin, '-i', 'localhost,', str(playbook)], cwd=tmp_path, env=env,
                              capture_output=True, text=True, timeout=120, check=False)
        return proc.returncode, proc.stdout + proc.stderr, server.posts
    finally:
        server.close()


def test_success_first_try_sends_once(tmp_path):
    rc, out, posts = run_notify(tmp_path, [204])
    assert rc == 0, out
    assert len(posts) == 1, out
    assert posts[0]['embeds'][0]['title'] == 'Test Retry'
    assert 'PLAY_CONTINUED attempts=1 http_code=204' in out, out


def test_rate_limit_is_retried_until_delivered(tmp_path):
    rc, out, posts = run_notify(tmp_path, [429, 429, 204])
    assert rc == 0, out
    assert len(posts) == 3, out
    assert 'PLAY_CONTINUED attempts=3 http_code=204' in out, out


def test_permanent_failure_retries_then_play_continues(tmp_path):
    rc, out, posts = run_notify(tmp_path, [500])
    assert rc == 0, out
    assert len(posts) == 4, out  # first try + retries: 3
    assert 'PLAY_CONTINUED' in out and 'http_code=500' in out, out
    assert 'failed=0' in out, out


@pytest.mark.parametrize('status', [404, 401])
def test_permanent_client_error_is_not_retried(tmp_path, status):
    """A revoked or wrong webhook (404/401/403) fails every retry too: one post, then the play goes on."""
    rc, out, posts = run_notify(tmp_path, [status, 204])
    assert rc == 0, out
    assert len(posts) == 1, out
    assert 'PLAY_CONTINUED attempts=1 http_code=%d' % status in out, out
    assert 'failed=0' in out, out


def test_server_error_then_success_is_retried(tmp_path):
    rc, out, posts = run_notify(tmp_path, [502, 204])
    assert rc == 0, out
    assert len(posts) == 2, out
    assert 'PLAY_CONTINUED attempts=2 http_code=204' in out, out


def test_connection_error_is_retried(tmp_path):
    rc, out, posts = run_notify(tmp_path, [0, 204])
    assert rc == 0, out
    assert len(posts) == 2, out
    assert 'PLAY_CONTINUED attempts=2 http_code=204' in out, out

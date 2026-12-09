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


def run_notify(tmp_path, statuses, notify_file=NOTIFY, notify_vars=None):
    """Run notify_file once against a server answering `statuses`; return (rc, output, posts).

    notify_vars are added to (and override) the alert's own vars on the include."""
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
                {'name': 'Send the alert', 'ansible.builtin.include_tasks': str(notify_file), 'vars': dict({
                    'discord_name': 'Test', 'discord_operation': 'Retry', 'discord_status': 'failed',
                    'discord_color': 15158332, 'discord_timestamp': '2026-01-01T00:00:00Z'}, **(notify_vars or {}))},
                {'name': 'Play continued', 'ansible.builtin.debug': {
                    'msg': 'PLAY_CONTINUED attempts={{ _discord_result.attempts | default(1) }}'
                           ' http_code={{ _discord_result.http_code | default("none") }}'
                           ' delivered={{ _notify_delivered | default("unset") }}'}},
            ],
        }]))
        env = dict(os.environ,
                   ANSIBLE_COLLECTIONS_PATH=os.pathsep.join(
                       [str(shadow), str(source.parents[5])]),
                   # The repo's filter_plugins/ (discord_embed_limits), found next to the playbook in a real run.
                   ANSIBLE_FILTER_PLUGINS=str(ROOT / 'filter_plugins'),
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


# --- Discord size limits and _notify_delivered -------------------------------------------------------------------

def _u16(text):
    """Length as Discord's limits count it (UTF-16 code units, never less than characters)."""
    return len(str(text).encode('utf-16-le')) // 2


def discord_limit_violations(embed):
    """Every Discord embed limit the posted embed breaks (any one = HTTP 400 from Discord)."""
    bad = []
    if _u16(embed.get('title', '')) > 256:
        bad.append('title > 256')
    if _u16(embed.get('description', '')) > 4096:
        bad.append('description > 4096')
    if _u16((embed.get('footer') or {}).get('text', '')) > 2048:
        bad.append('footer > 2048')
    if _u16((embed.get('author') or {}).get('name', '')) > 256:
        bad.append('author > 256')
    fields = embed.get('fields') or []
    if len(fields) > 25:
        bad.append('%d fields > 25' % len(fields))
    total = sum(_u16(x) for x in (embed.get('title', ''), embed.get('description', ''),
                                  (embed.get('footer') or {}).get('text', ''),
                                  (embed.get('author') or {}).get('name', '')))
    for i, f in enumerate(fields):
        name, value = str(f.get('name', '')), str(f.get('value', ''))
        total += _u16(name) + _u16(value)
        if not name.strip() or _u16(name) > 256:
            bad.append('field %d name empty or > 256' % i)
        if not value.strip() or _u16(value) > 1024:
            bad.append('field %d value empty or > 1024' % i)
    if total > 6000:
        bad.append('total %d > 6000' % total)
    return bad


def test_success_sets_delivered(tmp_path):
    rc, out, posts = run_notify(tmp_path, [204])
    assert rc == 0, out
    assert 'http_code=204 delivered=True' in out, out


def test_bad_request_is_final_and_not_delivered(tmp_path):
    """A 400 (what Discord answers an embed over its limits) is not retried and leaves _notify_delivered false."""
    rc, out, posts = run_notify(tmp_path, [400, 204])
    assert rc == 0, out
    assert len(posts) == 1, out
    assert 'PLAY_CONTINUED attempts=1 http_code=400 delivered=False' in out, out
    assert 'failed=0' in out, out


def test_oversized_and_empty_fields_are_clamped_and_delivered(tmp_path):
    """A finding list of 300 host lines (> 1024), an empty value, an over-long name and value, 30 fields and a
    300-char title. Every limit holds in what is posted, the list ends in "… +N more", the empty value becomes
    "—", fields over the 6000 total are replaced by a count, and the Task Log link is kept."""
    lines = ['host%03d.lan · app: 1.2.%d → 1.2.%d' % (i, i, i + 1) for i in range(300)]
    fields = ([{'name': 'Update available', 'value': '\n'.join(lines)},
               {'name': 'Empty', 'value': ''},
               {'name': 'N' * 300, 'value': 'x' * 2000, 'inline': True}]
              + [{'name': 'Field %d' % i, 'value': 'v' * 900} for i in range(27)])
    rc, out, posts = run_notify(tmp_path, [204], notify_vars={
        'discord_status': 'warning', 'discord_detail': 'd' * 500, 'discord_title': 'unused',
        'discord_operation': 'R' * 300, 'discord_fields': fields,
        '_semaphore_task_url': 'http://127.0.0.1/project/1/tasks/42'})
    assert rc == 0, out
    assert len(posts) == 1, out
    assert 'http_code=204 delivered=True' in out, out
    embed = posts[0]['embeds'][0]
    assert discord_limit_violations(embed) == [], embed
    got = embed['fields']
    first = got[0]['value']
    assert first.startswith(lines[0] + '\n'), first[:200]
    kept = first.split('\n')[:-1]
    assert kept == lines[:len(kept)], 'whole lines are kept, in order'
    assert first.split('\n')[-1] == '… +%d more' % (300 - len(kept)), first[-50:]
    assert got[1] == {'name': 'Empty', 'value': '—'}, got[1]
    assert got[2]['inline'] is True and got[2]['name'].endswith('more chars'), got[2]
    assert got[2]['value'].endswith('more chars') and 1000 < len(got[2]['value']) <= 1024, got[2]
    assert len(got) < 25, 'the 6000 total, not the 25-field cap, decides here'
    assert got[-1]['name'] == '🔗 Task Log' and '/tasks/42' in got[-1]['value'], got[-1]
    assert got[-2]['name'] == '…' and got[-2]['value'].endswith('more fields not shown'), got[-2]
    assert embed['title'].startswith('Test RRR') and embed['description'].startswith('Warning — ddd'), embed['title']


def test_small_alert_is_posted_unchanged(tmp_path):
    """An alert within every limit is posted exactly as before (no marker field, nothing cut)."""
    fields = [{'name': 'Checks', 'value': 'a\nb', 'inline': True}, {'name': 'Host', 'value': 'core'}]
    rc, out, posts = run_notify(tmp_path, [204], notify_vars={'discord_fields': fields, 'discord_detail': 'x'})
    assert rc == 0, out
    embed = posts[0]['embeds'][0]
    assert embed['fields'] == fields, embed['fields']
    assert embed['description'] == 'Failed — x'
    assert embed['title'] == 'Test Retry'

"""The smaller Python robustness items (remediation #55). Every API, socket and subprocess is faked."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
# A script run on its host imports its siblings (files/pia/discord_post.py and the filter_plugins/discord_embed.py
# deployed next to it) from its own directory, which Python puts first on sys.path; loading it by path here does not,
# so add those directories once.
for _d in ('files/pia', 'filter_plugins'):
    if str(ROOT / _d) not in sys.path:
        sys.path.insert(0, str(ROOT / _d))


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


beszel = _load('files/beszel/beszel_sync.py', 'beszel_sync')
metube = _load('files/metube/metube_status.py', 'metube_status')
fast_check = _load('files/metube/fast_check.py', 'fast_check_robustness')
pia = _load('files/pia/pia_wg_rotate.py', 'pia_wg_rotate')
pve_cli = _load('scripts/pve_cli.py', 'pve_cli')


# ── beszel_sync: user_settings record ────────────────────────────────────────

def test_own_user_settings_picks_the_logged_in_user():
    records = [{'id': 'other', 'user': 'u2'}, {'id': 'mine', 'user': 'u1'}]
    assert beszel.own_user_settings(records, 'u1')['id'] == 'mine'


def test_own_user_settings_lone_record_without_user_field():
    assert beszel.own_user_settings([{'id': 'only'}], 'u1')['id'] == 'only'


@pytest.mark.parametrize('records', [[], [{'id': 'other', 'user': 'u2'}]])
def test_own_user_settings_none_is_an_error(records):
    with pytest.raises(RuntimeError, match='no user_settings record'):
        beszel.own_user_settings(records, 'u1')


class FakeHub:
    """The hub API: no systems yet, a system create that fails, everything else accepted."""
    calls = []

    def __init__(self, url):
        self.url = url

    def login(self, user, password):
        return 'u1'

    def list(self, collection):
        return {'user_settings': [{'id': 's1', 'user': 'u1', 'settings': {'webhooks': []}}]}.get(collection, [])

    def call(self, method, path, body=None, timeout=20):
        FakeHub.calls.append((method, path))
        if path == '/api/beszel/getkey':
            return 200, {'v': '0.18.0'}
        if method == 'POST' and path.endswith('/systems/records'):
            return 400, {'message': 'bad'}
        return 200, {}


def _run_beszel(tmp_path, monkeypatch, capsys, desired, *extra):
    (tmp_path / 'desired.json').write_text(json.dumps(desired))
    monkeypatch.setattr(beszel, 'Hub', FakeHub)
    monkeypatch.setenv('BESZEL_USER', 'u')
    monkeypatch.setenv('BESZEL_PASSWORD', 'p')
    monkeypatch.delenv('BESZEL_WEBHOOK', raising=False)
    monkeypatch.setattr('sys.argv', ['beszel_sync.py', '--hub-url', 'http://hub.invalid',
                                     '--desired', str(tmp_path / 'desired.json'), *extra])
    FakeHub.calls = []
    rc = beszel.main()
    return rc, json.loads(capsys.readouterr().out)


def test_alert_of_a_failed_system_create_is_reported(tmp_path, monkeypatch, capsys):
    desired = [{'key': 'a', 'name': 'a', 'address': '192.0.2.1', 'port': 45876,
                'alerts': {'CPU': {'value': 90, 'min': 10}}, 'monitors': []}]
    rc, result = _run_beszel(tmp_path, monkeypatch, capsys, desired, '--apply')
    assert rc == 1
    assert result['errors'] == ["create a: HTTP 400 {'message': 'bad'}",
                                'alert a/CPU: skipped, the system was not created']
    assert ('POST', '/api/collections/alerts/records') not in FakeHub.calls


def test_missing_user_settings_is_a_clean_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(FakeHub, 'list', lambda self, c: [])
    (tmp_path / 'desired.json').write_text('[]')
    monkeypatch.setattr(beszel, 'Hub', FakeHub)
    monkeypatch.setenv('BESZEL_USER', 'u')
    monkeypatch.setenv('BESZEL_PASSWORD', 'p')
    monkeypatch.setattr('sys.argv', ['beszel_sync.py', '--hub-url', 'http://hub.invalid',
                                     '--desired', str(tmp_path / 'desired.json')])
    assert beszel.main() == 1
    assert 'no user_settings record' in capsys.readouterr().err


# ── metube_status: CONNACK read ──────────────────────────────────────────────

class ChunkSocket:
    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.sent = []

    def recv(self, n):
        if not self.chunks:
            return b''
        chunk = self.chunks.pop(0)
        assert len(chunk) <= n
        return chunk

    def sendall(self, data):
        self.sent.append(data)

    def settimeout(self, t):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_recv_exact_joins_short_reads():
    assert metube._recv_exact(ChunkSocket([b'\x20', b'\x02\x00', b'\x00']), 4) == b'\x20\x02\x00\x00'
    assert metube._recv_exact(ChunkSocket([b'\x20\x02']), 4) == b'\x20\x02'   # peer closed early


@pytest.mark.parametrize('chunks,ok', [
    ([b'\x20\x02', b'\x00\x00'], True),        # a split CONNACK is accepted (was "broker refused")
    ([b'\x20\x02\x00\x05'], False),            # return code 5: not authorised
    ([b'\x20\x02'], False),                    # connection closed mid-CONNACK
])
def test_publish_connack(monkeypatch, chunks, ok):
    sock = ChunkSocket(chunks)
    monkeypatch.setattr(metube.socket, 'create_connection', lambda addr, timeout: sock)
    cfg = {'host': 'broker.invalid', 'port': 1883, 'user': 'u', 'password': 'p'}
    if ok:
        metube.publish(cfg, [('t/state', 'ON')])
        assert sock.sent[-1] == b'\xe0\x00'    # DISCONNECT after the PUBLISH
    else:
        with pytest.raises(RuntimeError, match='broker refused'):
            metube.publish(cfg, [('t/state', 'ON')])


# ── fast_check: error text ───────────────────────────────────────────────────

@pytest.mark.parametrize('fn,args', [
    ('list_channel_videos', ('https://video.example/c', '/nonexistent')),
    ('max_available_height', ('https://video.example/v', '/nonexistent')),
    ('get_source_duration', ('https://video.example/v', '/nonexistent')),
    ('get_file_duration', ('/nonexistent.mkv',)),
])
def test_fast_check_errors_are_text(monkeypatch, fn, args):
    monkeypatch.setattr(fast_check.subprocess, 'run',
                        lambda *a, **kw: SimpleNamespace(returncode=1, stdout='', stderr='warn\nERROR: gone\n'))
    with pytest.raises(RuntimeError) as exc:
        getattr(fast_check, fn)(*args)
    assert str(exc.value) == 'ERROR: gone'     # was "['ERROR: gone']"


def test_fast_check_error_default_when_stderr_empty(monkeypatch):
    monkeypatch.setattr(fast_check.subprocess, 'run',
                        lambda *a, **kw: SimpleNamespace(returncode=1, stdout='', stderr=''))
    with pytest.raises(RuntimeError, match='^yt-dlp -F failed$'):
        fast_check.max_available_height('https://video.example/v', '/nonexistent')


# ── pia_wg_rotate: docker inspect timeout ────────────────────────────────────

def test_container_running_times_out_as_not_running(monkeypatch):
    def hang(cmd, **kw):
        assert kw.get('timeout'), 'docker inspect needs a timeout'
        raise subprocess.TimeoutExpired(cmd, kw['timeout'])
    monkeypatch.setattr(pia.subprocess, 'run', hang)
    assert pia.container_running('wg') is False


# ── pve_cli: vm stop needs --confirm ─────────────────────────────────────────

def _pve(monkeypatch, argv):
    posts = []
    monkeypatch.setattr(pve_cli, 'find_vm_node', lambda config, vmid: 'node1')
    monkeypatch.setattr(pve_cli, 'api_post', lambda path, config, data=None, timeout=None: posts.append(path) or {})
    args = pve_cli.build_parser().parse_args(argv)
    return args, posts


def test_vm_stop_without_confirm_is_refused(monkeypatch, capsys):
    args, posts = _pve(monkeypatch, ['vm', 'stop', '101'])
    with pytest.raises(SystemExit) as exc:
        pve_cli.cmd_vm_stop(args, {})
    assert exc.value.code == 1
    assert posts == []
    assert '--confirm' in capsys.readouterr().err


def test_vm_stop_with_confirm(monkeypatch, capsys):
    args, posts = _pve(monkeypatch, ['vm', 'stop', '101', '--confirm'])
    pve_cli.cmd_vm_stop(args, {})
    assert posts == ['/api2/json/nodes/node1/qemu/101/status/stop']
    assert json.loads(capsys.readouterr().out)['status'] == 'ok'

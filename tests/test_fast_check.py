"""files/metube/fast_check.py (remediation #19, #28).

`--dry-run` must change nothing: it used to record never-sent videos as dispatched (8 h later the reconciler
re-queued them and alerted "failed to download"), freeze a new channel's baseline (the real run then skipped
its videos) and write the log file. yt-dlp, MeTube and Discord are faked: nothing here runs yt-dlp or opens a
connection.
"""
import importlib.util
import json
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('fast_check', ROOT / 'files' / 'metube' / 'fast_check.py')
fc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fc)

OLD = 'https://video.example/old'
NEW = 'https://video.example/new'
CHANNEL_LIST = f"""#YouTube
{OLD} #known
{NEW}
#Twitch
https://video.example/twitch
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A state dir with an already-seeded channel, a pending video due for dispatch and a dispatched video that has
    used up its re-dispatches (so the next pass gives up and alerts). Returns a runner and a call log."""
    state = tmp_path / 'state'
    state.mkdir()
    (tmp_path / 'channel_list').write_text(CHANNEL_LIST)
    (tmp_path / 'archive').write_text('youtube done1\n')
    now = time.time()
    (state / 'seeded_channels.json').write_text(json.dumps({OLD: ['base1']}))
    (state / 'pending.json').write_text(json.dumps({
        'due1': {'url': 'https://video.example/v/due1', 'next_check_at': now - 1, 'attempts': 0,
                 'first_seen_at': now - 60}}))
    (state / 'dispatched.json').write_text(json.dumps({
        'stuck1': {'url': 'https://video.example/v/stuck1', 'dispatched_at': now - 9 * 3600,
                   'redispatch_count': fc.MAX_REDISPATCH}}))
    (state / 'alert_webhook').write_text('https://hooks.example/x')

    calls = {'add': [], 'alerts': []}
    listings = {OLD: [('base1', 'u-base1'), ('fresh1', 'https://video.example/v/fresh1')],
                NEW: [('n1', 'https://video.example/v/n1'), ('n2', 'https://video.example/v/n2')]}
    monkeypatch.setattr(fc, 'list_channel_videos', lambda url, probe, allow_members=False: listings[url])
    monkeypatch.setattr(fc, 'max_available_height', lambda url, probe: 1080)

    def fake_urlopen(req, timeout=None):
        if req.full_url == fc.METUBE_ADD_URL:
            calls['add'].append(json.loads(req.data)['url'])
        else:
            calls['alerts'].append(json.loads(req.data))

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b''
        return _Resp()
    monkeypatch.setattr(fc.urllib.request, 'urlopen', fake_urlopen)

    def run(*extra, state_dir=state):
        monkeypatch.setattr('sys.argv', ['fast_check.py', '--platform', 'youtube',
                                         '--channel-list', str(tmp_path / 'channel_list'),
                                         '--archive', str(tmp_path / 'archive'),
                                         '--state-dir', str(state_dir), *extra])
        fc.main()
    return run, state, calls


def _snapshot(d):
    return {p.name: p.read_bytes() for p in sorted(d.iterdir())}


def test_dry_run_writes_nothing_and_sends_nothing(env):
    run, state, calls = env
    before = _snapshot(state)
    run('--dry-run')
    assert _snapshot(state) == before          # no state, no baseline, no fast_check.log
    assert calls == {'add': [], 'alerts': []}  # no MeTube /add, no Discord alert


def test_dry_run_does_not_create_a_missing_state_dir(env, tmp_path):
    run, _state, calls = env
    fresh = tmp_path / 'never-run'
    run('--dry-run', state_dir=fresh)
    assert not fresh.exists()
    assert calls == {'add': [], 'alerts': []}


def test_real_run_dispatches_seeds_and_alerts(env):
    """The same fixture without --dry-run: proves the dry-run test exercises every write path."""
    run, state, calls = env
    run()
    seeded = json.loads((state / 'seeded_channels.json').read_text())
    pending = json.loads((state / 'pending.json').read_text())
    dispatched = json.loads((state / 'dispatched.json').read_text())
    assert seeded[NEW] == ['n1', 'n2']                     # the new channel's baseline is frozen
    assert 'due1' in dispatched and 'due1' not in pending  # the due video was sent and recorded
    assert 'fresh1' in dispatched                          # a new video on the seeded channel was queued and sent
    assert dispatched['stuck1']['alerted'] is True
    assert sorted(calls['add']) == ['https://video.example/v/due1', 'https://video.example/v/fresh1']
    assert len(calls['alerts']) == 1 and 'stuck1' in calls['alerts'][0]['embeds'][0]['description']
    assert (state / 'fast_check.log').is_file()


@pytest.mark.parametrize('text,section,expected', [
    (CHANNEL_LIST, 'youtube', [OLD, NEW]),
    (CHANNEL_LIST, 'twitch', ['https://video.example/twitch']),
    ('# YouTube\n\nnot-a-url\n', 'youtube', []),
])
def test_parse_channel_urls(tmp_path, text, section, expected):
    p = tmp_path / 'cl'
    p.write_text(text)
    assert fc.parse_channel_urls(str(p), section) == expected


def test_channels_allowing_members(tmp_path):
    p = tmp_path / 'cl'
    p.write_text(f'#YouTube\n{OLD} #nick #allow-members\n{NEW} #nick\n')
    assert fc.channels_allowing_members(str(p), 'youtube') == {OLD}


def test_read_download_archive(tmp_path):
    p = tmp_path / 'archive'
    p.write_text('youtube a\ntwitchvod b\nyoutube c\nmalformed\n')
    assert fc.read_download_archive(str(p), 'youtube') == {'a', 'c'}
    assert fc.read_download_archive(str(tmp_path / 'missing'), 'youtube') == set()

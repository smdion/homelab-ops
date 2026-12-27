"""Live PIA alerts (plan O-PIA, owner decision D25) and the shared Discord post (files/pia/discord_post.py).

pia_port_forward.py alerts on a state change only: once when ALERT_AFTER_FAILURES cycles in a row have failed and
once when a cycle succeeds after that alert. pia_wg_rotate.py posts through the same helper, which clamps the embed
with filter_plugins/discord_embed.py (deployed next to the scripts on liberty, as here on sys.path).
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _d in ('files/pia', 'filter_plugins'):
    if str(ROOT / _d) not in sys.path:
        sys.path.insert(0, str(ROOT / _d))

import discord_post  # noqa: E402
import pia_port_forward as ppf  # noqa: E402
import pia_wg_rotate  # noqa: E402

STYLE = {'webhook_id': '1', 'webhook_token': 't', 'author': 'liberty', 'icon': 'i', 'thumbnail': 'th',
         'color_success': '65280', 'color_failure': '16711680'}


@pytest.fixture
def run(tmp_path, monkeypatch):
    """main() with the files in tmp_path, a scripted cycle() and Discord captured."""
    (tmp_path / 'config.json').write_text(json.dumps({'discord': STYLE}))
    monkeypatch.setattr(ppf, 'CONFIG_PATH', str(tmp_path / 'config.json'))
    monkeypatch.setattr(ppf, 'STATE_PATH', str(tmp_path / 'state.json'))
    monkeypatch.setattr(ppf, 'LOG_PATH', str(tmp_path / 'pia_pf.log'))
    sent = []
    monkeypatch.setattr(discord_post, 'post', lambda style, title, status, detail, fields, agent:
                        sent.append((title, status, detail, dict((n, v) for n, v, _ in fields))))
    clock = {'now': 1_000_000}
    monkeypatch.setattr(ppf.time, 'time', lambda: clock['now'])

    def step(error):
        def cycle(cfg, state, now):
            state['port'] = 51413
            return (0, None) if error is None else (1, error)
        monkeypatch.setattr(ppf, 'cycle', cycle)
        rc = ppf.main()
        clock['now'] += 900
        return rc, json.loads((tmp_path / 'state.json').read_text())

    return step, sent


def test_one_failed_cycle_does_not_alert(run):
    step, sent = run
    rc, state = step('curl in container failed rc=28')
    assert rc == 1 and sent == [] and state['fail_count'] == 1
    rc, state = step(None)
    assert rc == 0 and sent == []  # recovered before an alert: nothing to say
    assert 'fail_count' not in state and 'alerted' not in state


def test_alerts_once_on_the_second_failure_and_once_on_recovery(run):
    step, sent = run
    step('PIA refresh failed: timeout')
    step('PIA refresh failed: timeout')
    step('PIA refresh failed: timeout')
    assert len(sent) == 1
    title, status, detail, fields = sent[0]
    assert (title, status, detail) == ('PIA Port Forward', 'failed', '2 refreshes in a row failed')
    assert fields['Last error'] == 'PIA refresh failed: timeout'
    rc, state = step(None)
    assert rc == 0 and len(sent) == 2
    title, status, detail, fields = sent[1]
    assert (status, detail) == ('successful', 'port 51413 bound again')
    assert fields['Down for'] == 'about 45 min (3 failed cycles)'  # first failure to this success, 3 ticks
    assert not {'fail_count', 'failing_since', 'alerted'} & set(state)


def test_a_new_outage_alerts_again(run):
    step, sent = run
    for error in ('x', 'x', None, 'y', 'y'):
        step(error)
    assert [s[1] for s in sent] == ['failed', 'successful', 'failed']


def test_missing_config_returns_1_without_alerting(run, tmp_path):
    step, sent = run
    (tmp_path / 'config.json').unlink()
    assert ppf.main() == 1 and sent == []


def test_embed_shape_matches_notify_yaml():
    payload = discord_post.build(STYLE, 'PIA Port Forward', 'failed', 'down', [('A', 'b', True)])
    embed = payload['embeds'][0]
    assert payload['username'] == 'Ansible Bot'
    assert embed['title'] == 'PIA Port Forward' and embed['description'] == 'Failed — down'
    assert embed['color'] == 16711680 and embed['author']['name'] == 'liberty'
    assert embed['fields'] == [{'name': 'A', 'value': 'b', 'inline': True}]
    assert discord_post.build(STYLE, 't', 'successful', 'ok', [])['embeds'][0]['color'] == 65280


def test_post_never_raises(monkeypatch):
    assert discord_post.post({}, 't', 'failed', 'd', [], 'agent') is None  # no webhook configured
    assert discord_post.post(None, 't', 'failed', 'd', [], 'agent') is None

    def boom(*args, **kwargs):
        raise OSError('network down')
    monkeypatch.setattr(discord_post.urllib.request, 'urlopen', boom)
    assert discord_post.post(STYLE, 't', 'failed', 'd', [], 'agent') == 'network down'
    assert discord_post.post(dict(STYLE, color_failure='not a number'), 't', 'failed', 'd', [], 'a')


def test_a_long_error_is_clamped_to_discord_limits():
    """The same limits notify.yaml applies: a field value over 1024 would make Discord refuse the whole post."""
    payload = discord_post.build(STYLE, 'PIA Port Forward', 'failed', 'down', [('Last error', 'x' * 5000, False)])
    value = payload['embeds'][0]['fields'][0]['value']
    assert len(value) <= 1024 and value.endswith('more chars')


def test_deploy_copies_the_helpers_before_the_scripts():
    import yaml
    plays = yaml.safe_load((ROOT / 'deploy_pia_port_forward.yaml').read_text())
    names = [t.get('name', '') for t in plays[0]['tasks']]
    helpers = next(t for t in plays[0]['tasks'] if 'Discord helpers' in t.get('name', ''))
    assert helpers['loop'] == ['filter_plugins/discord_embed.py', 'files/pia/discord_post.py']
    first_script = min(names.index('Deploy pia_port_forward.py'), names.index('Deploy pia_wg_rotate.py'))
    assert names.index(helpers['name']) < first_script


def test_rotation_alerts_use_the_shared_embed(monkeypatch):
    sent = []
    monkeypatch.setattr(discord_post, 'post', lambda *args: sent.append(args) or 'refused')
    logged = []
    monkeypatch.setattr(pia_wg_rotate, 'log', logged.append)
    pia_wg_rotate.notify({'discord': STYLE}, 'successful', 'PIAVPN - SWE', [('Server', 'se1', True)])
    assert sent[0][1:5] == ('PIA VPN Rotation', 'successful', 'PIAVPN - SWE', [('Server', 'se1', True)])
    assert logged == ['WARNING: Discord notification failed: refused']

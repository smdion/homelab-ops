"""filter_plugins/discord_embed.py (Discord embed limits) and the notify.yaml / report_db_log.yaml expressions
around it: unit tests. The end-to-end post through the real notify.yaml is in tests/tasks/test_notify_discord_retry.py."""

import discord_embed as de
import pytest
import yaml
from conftest import ROOT, render


def _u16(text):
    return len(str(text).encode('utf-16-le')) // 2


def assert_within_limits(embed):
    assert _u16(embed.get('title', '')) <= 256
    assert _u16(embed.get('description', '')) <= 4096
    assert _u16((embed.get('footer') or {}).get('text', '')) <= 2048
    assert _u16((embed.get('author') or {}).get('name', '')) <= 256
    assert len(embed['fields']) <= 25
    for f in embed['fields']:
        assert f['name'].strip() and _u16(f['name']) <= 256, f
        assert f['value'].strip() and _u16(f['value']) <= 1024, f
    assert de.embed_total(embed) <= 6000


@pytest.mark.parametrize('text, title', [
    ('core Host Setup', 'Core Host Setup'), ('amp Host Setup', 'AMP Host Setup'), ('Amp DR Provision', 'AMP DR Provision'),
    ('Unifi Update', 'UniFi Update'), ('unraid Backup', 'unRAID Backup'), ('Monitoring Weekly sync', 'Monitoring Weekly Sync'),
    ('ledgr-test4 Host Setup', 'Ledgr-test4 Host Setup'), ('Docker Move to core', 'Docker Move to Core')])
def test_every_title_is_capitalized_the_same_way(text, title):
    assert de.alert_title(text) == title
    assert de.alert_title(title) == title


def test_field_names_start_with_a_capital():
    names = ['✅ zipline', '❌ core', 'What changed (2)', '⚠️ Pull failed', '✅ ansible-core', '…', '']
    got = de.alert_headings([{'name': n, 'value': 'v'} for n in names])
    assert [f['name'] for f in got] == ['✅ Zipline', '❌ Core', 'What changed (2)', '⚠️ Pull failed', '✅ ansible-core', '…', '']


def test_hosts_are_spelled_as_in_guacamole():
    model = yaml.safe_load((ROOT / 'vars/definitions/hosts.yaml').read_text())['host_model']['hosts']
    names = {key: h['guacamole']['name'] for key, h in model.items() if h.get('guacamole')}
    assert len(names) > 10
    assert {key: de.alert_title(key) for key in names} == names


def test_small_embed_unchanged():
    embed = {'title': 'Docker Backup', 'description': 'Failed — x', 'color': 1,
             'fields': [{'name': 'a', 'value': 'b', 'inline': True}], 'footer': {'text': 'f'},
             'author': {'name': 'host', 'icon_url': 'u'}}
    assert de.discord_embed_limits(embed) == embed


def test_lines_cut_at_line_boundary_with_count():
    lines = ['host%03d.lan' % i for i in range(200)]
    out = de.clip('\n'.join(lines), 1024)
    assert _u16(out) <= 1024
    kept = out.split('\n')[:-1]
    assert kept == lines[:len(kept)]
    assert out.split('\n')[-1] == '… +%d more' % (200 - len(kept))


def test_single_line_cut_with_char_count():
    out = de.clip('x' * 5000, 4096)
    assert _u16(out) <= 4096 and out.endswith('more chars')
    assert out.endswith('… +%d more chars' % (5000 - out.index('…')))


def test_utf16_counting_for_emoji():
    out = de.clip('😀' * 600, 1024)  # 1200 UTF-16 units, 600 characters
    assert _u16(out) <= 1024 and out.endswith('more chars')


@pytest.mark.parametrize('value', ['', '   ', None])
def test_empty_values_and_names_become_dash(value):
    out = de.discord_embed_limits({'fields': [{'name': value, 'value': value}]})
    assert out['fields'] == [{'name': '—', 'value': '—'}]


@pytest.mark.parametrize('sep', ['; ', ' | '])
def test_a_long_one_line_list_becomes_bullets(sep):
    parts = ['finding %d (one%stwo) %s' % (i, sep, 'x' * 50) for i in range(3)]
    out = de.discord_embed_limits({'fields': [{'name': 'n', 'value': sep.join(parts)}]})
    assert out['fields'][0]['value'].split('\n') == ['• ' + p for p in parts]


@pytest.mark.parametrize('text', [
    'a; b; c',                                              # short
    'x' * 200 + '; y',                                      # two parts: a sentence
    'first line; ' + 'x' * 200 + '; c\n• laid out; by; hand',  # the caller made lines
])
def test_other_texts_keep_their_form(text):
    assert de.discord_embed_limits({'fields': [{'name': 'n', 'value': text}]})['fields'][0]['value'] == text


def test_non_string_value_is_text():
    out = de.discord_embed_limits({'fields': [{'name': 'Count', 'value': 3, 'inline': 'yes'}]})
    assert out['fields'] == [{'name': 'Count', 'value': '3', 'inline': True}]


def test_field_cap_keeps_extra_fields_and_counts_dropped():
    fields = [{'name': 'f%d' % i, 'value': 'v'} for i in range(40)]
    task_log = [{'name': '🔗 Task Log', 'value': '[View](http://x/tasks/1)', 'inline': False}]
    out = de.discord_embed_limits({'title': 't', 'fields': fields}, task_log)
    assert len(out['fields']) == 25
    assert out['fields'][:23] == [{'name': 'f%d' % i, 'value': 'v'} for i in range(23)]
    assert out['fields'][23] == {'name': '…', 'value': '+17 more fields not shown', 'inline': False}
    assert out['fields'][24] == task_log[0]
    assert_within_limits(out)


def test_total_over_6000_drops_last_fields_then_cuts_description():
    embed = {'title': 'T' * 300, 'description': 'd' * 5000, 'footer': {'text': 'f' * 3000},
             'author': {'name': 'a' * 300},
             'fields': [{'name': 'n' * 300, 'value': 'v' * 2000} for _ in range(10)]}
    out = de.discord_embed_limits(embed, [{'name': 'Task', 'value': 'link'}])
    assert_within_limits(out)
    assert out['fields'][-1] == {'name': 'Task', 'value': 'link'}
    assert out['fields'][-2]['name'] == '…'


def test_input_is_not_modified():
    embed = {'title': 'T' * 300, 'fields': [{'name': 'a', 'value': ''}]}
    de.discord_embed_limits(embed)
    assert embed == {'title': 'T' * 300, 'fields': [{'name': 'a', 'value': ''}]}


# --- notify.yaml expressions -------------------------------------------------------------------------------------

def _notify_task(name):
    tasks = yaml.safe_load((ROOT / 'tasks' / 'common' / 'notify.yaml').read_text())
    found = [t for t in tasks if t.get('name') == name]
    assert len(found) == 1, name
    return found[0]


DELIVERED = _notify_task('Record whether the Discord alert was delivered')['ansible.builtin.set_fact'][
    '_notify_delivered']
WEBHOOK = {'vault_discord_webhook_id': '1', 'vault_discord_webhook_token': 't'}


@pytest.mark.parametrize('variables, expected', [
    (dict(WEBHOOK, ansible_check_mode=False, _discord_result={'http_code': 204}), True),
    (dict(WEBHOOK, ansible_check_mode=False, _discord_result={'http_code': 200}), True),
    (dict(WEBHOOK, ansible_check_mode=False, _discord_result={'http_code': 400}), False),
    (dict(WEBHOOK, ansible_check_mode=False, _discord_result={'http_code': 429}), False),
    (dict(WEBHOOK, ansible_check_mode=False, _discord_result={'http_code': -1}), False),
    (dict(WEBHOOK, ansible_check_mode=False, _discord_result={'skipped': True}), False),
    (dict(WEBHOOK, ansible_check_mode=True, _discord_result={'skipped': True}), False),
    ({'ansible_check_mode': False, '_discord_result': {'skipped': True}}, True),  # no webhook configured
])
def test_notify_delivered(variables, expected):
    assert render(DELIVERED, variables) is expected


ALERT_DETAIL = _notify_task('Record the alert in the logging DB')['ansible.mariadb.mariadb_query']['positional_args'][4]


def test_alert_log_marks_undelivered():
    out = render(ALERT_DETAIL, {'_notify_delivered': False, '_discord_result': {'http_code': 400},
                                'discord_detail': '3 checks'})
    assert out == '[NOT DELIVERED to Discord: HTTP 400] 3 checks'


def test_alert_log_detail_unchanged_when_delivered():
    assert render(ALERT_DETAIL, {'_notify_delivered': True, 'discord_detail': '3 checks'}) == '3 checks'
    assert render(ALERT_DETAIL, {'discord_description': 'legacy'}) == 'legacy'


# --- report_db_log.yaml: check_value fits VARCHAR(255) ----------------------------------------------------------

def test_db_log_value_cut_to_255():
    task = yaml.safe_load((ROOT / 'tasks' / 'health' / 'report_db_log.yaml').read_text())[0]
    args_expr = task['ansible.mariadb.mariadb_query']['positional_args']
    rows = [{'hostname': 'h', 'check_name': 'c', 'status': 'ok', 'value': 'v' * 300, 'detail': 'd' * 300},
            {'hostname': 'h', 'check_name': 'c2', 'status': 'ok', 'value': 'short', 'detail': ''},
            {'hostname': 'h', 'check_name': 'c3', 'status': 'ok', 'value': 'w' * 258, 'detail': ''}]
    args = render(args_expr, {'_all_results': rows})
    assert len(args) == 15
    assert len(args[3]) == 255 and args[3].endswith('…')
    assert args[4] == 'd' * 300  # detail is TEXT: untouched
    assert args[8] == 'short'
    assert len(args[13]) == 255  # within truncate's default leeway: still cut

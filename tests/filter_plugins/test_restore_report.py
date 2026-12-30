"""tasks/restore/report_items.yaml: the alert of a restore of several stacks or game servers."""

import pytest
import yaml
from conftest import ROOT, render

NOTIFY = yaml.safe_load((ROOT / 'tasks/restore/report_items.yaml').read_text())[0]['vars']
GOOD = {'instance': 'Minecraft01', 'archive': 'amp_game_Minecraft01_2026-12-27_030000.tar.gz', 'failed': False}
BAD = {'instance': 'Valheim01', 'archive': 'x', 'failed': True, 'reason': 'the instance did not start'}


def _alert(items, **more):
    v = dict({'_report_key': 'instance', 'restore_failed': any(i['failed'] for i in items), '_report_items': items,
              'inventory_hostname_short': 'amp', '_restore_detail': ''}, **more)
    v['_report_good'] = render(NOTIFY['_report_good'], v)
    return {k: render(NOTIFY[k], v) for k in ('discord_fields', 'discord_status', 'discord_detail')}


def test_a_line_per_game_server_with_the_reason():
    alert = _alert([GOOD, BAD])
    good, bad = alert['discord_fields']
    assert good['name'] == '✅ Minecraft01' and 'not restored' not in good['value'] and good['value']
    assert (bad['name'], bad['value']) == ('❌ Valheim01', 'not restored: the instance did not start')
    assert alert['discord_status'].strip() == 'partial'
    assert alert['discord_detail'].strip() == '1 of 2 instance(s) restored on amp'


def test_status_when_all_or_none_worked():
    assert _alert([GOOD])['discord_status'].strip() == 'successful'
    assert _alert([BAD])['discord_status'].strip() == 'failed'


def _tasks(node):
    """Every task of restore_hosts.yaml by name, blocks included."""
    if isinstance(node, list):
        for n in node:
            yield from _tasks(n)
    elif isinstance(node, dict):
        if 'name' in node:
            yield node['name'], node
        for key in ('tasks', 'block', 'rescue', 'always'):
            yield from _tasks(node.get(key))


@pytest.mark.parametrize('stacks,servers,failed,reports', [
    ([], [], False, ['one result']),                      # a whole host, or stopped before the first one
    ([], [GOOD, BAD], True, ['game servers']),
    ([], [GOOD], False, ['game servers']),
    ([{'stack': 'auth', 'failed': True}], [], True, ['stacks'])])
def test_restore_hosts_sends_exactly_one_report(stacks, servers, failed, reports):
    tasks = dict(_tasks(yaml.safe_load((ROOT / 'restore_hosts.yaml').read_text())))
    v = {'_stack_restore_results': stacks, '_amp_restore_results': servers}
    flag = tasks['Set failed flag from the results']['ansible.builtin.set_fact']['restore_failed']
    assert render(flag, v) is failed
    names = {'Report the stacks': 'stacks', 'Report the AMP game servers': 'game servers',
             'Send notification': 'one result'}
    assert [short for name, short in names.items() if render('{{ %s }}' % tasks[name]['when'], v)] == reports
    assert tasks['Log restore to MariaDB']['when'] == tasks['Send notification']['when']


def test_a_run_that_stopped_afterwards_says_why():
    alert = _alert([GOOD], restore_failed=True, _restore_stopped='the disk is full')
    assert alert['discord_detail'].strip() == '1 of 1 instance(s) restored on amp, then the run stopped: the disk is full'


def test_a_good_run_does_not_say_that_it_stopped():
    """restore_appdata.yaml leaves "auth restored" in _restore_detail."""
    alert = _alert([GOOD], _restore_detail='auth restored', _report_note='no backup from 2026-12-20: Valheim01')
    assert alert['discord_detail'].strip() == (
        '1 of 1 instance(s) restored on amp. Also: no backup from 2026-12-20: Valheim01')

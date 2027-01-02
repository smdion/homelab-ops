"""filter_plugins/run_log.py: the texts that say what an update or deploy changed, and the alerts that use them."""

from pathlib import Path

import pytest
import yaml

from conftest import render
from run_log import apt_upgraded, container_changes, held_lines, stack_deploy_lines, update_lines

ROOT = Path(__file__).resolve().parents[2]

APT = """Reading package lists...
Preparing to unpack .../curl_8.5.0-3_amd64.deb ...
Unpacking curl (8.5.0-3) over (8.5.0-2) ...
Unpacking libssl3:amd64 (3.0.14) over (3.0.13) ...
Unpacking libssl3:i386 (3.0.14) over (3.0.13) ...
Unpacking linux-image-6.8.0-90 (6.8.0-90.1) ...
Setting up curl (8.5.0-3) ...
"""


def test_apt_upgraded_lists_each_package_once_with_its_versions():
    assert apt_upgraded(APT) == ['curl 8.5.0-2 → 8.5.0-3', 'libssl3 3.0.13 → 3.0.14', 'linux-image-6.8.0-90 6.8.0-90.1 (new)']
    assert apt_upgraded('') == apt_upgraded(None) == []


def test_update_lines_name_the_versions_or_say_it_is_a_new_build():
    assert update_lines([
        {'name': 'swag', 'updated': True, 'old_tag': '3.1.0', 'tag': '3.2.0'},
        {'name': 'redis', 'updated': True, 'old_tag': 'latest', 'tag': 'latest'},
        {'name': 'held', 'updated': False, 'old_tag': '1', 'tag': '2'},
        {'name': 'plugin', 'updated': True, 'old_version': '2026.11', 'new_version': '2026.12'},
        {'name': 'odd', 'updated': True},
    ]) == ['swag: 3.1.0 → 3.2.0', 'redis: new build of latest', 'plugin: 2026.11 → 2026.12', 'odd: new build of unknown version']
    assert update_lines(None) == []


def test_held_lines_say_what_waits_and_why():
    assert held_lines([
        {'name': 'airtrail', 'held': True, 'hold_reason': 'too_new', 'tag': '3.16.0', 'held_tag': '3.17.0'},
        {'name': 'redis', 'held': True, 'hold_reason': 'push_age_unknown_retag_failed', 'tag': 'latest', 'held_tag': 'latest'},
        {'name': 'swag', 'held': False, 'tag': '1'},
        {'name': 'plugin', 'updated': True},
    ], 3) == ['airtrail: 3.17.0 waits, 3.16.0 stays: it is less than 3 days old',
              'redis: a new build of latest waits: nobody says how old it is. Its tag could not be put back: the next deploy '
              'or restart installs it']
    assert held_lines(None, 3) == []


def test_container_changes_give_one_word_per_container():
    actions = [{'what': 'container', 'id': 'swag', 'status': 'Recreating'}, {'what': 'container', 'id': 'swag', 'status': 'Starting'},
               {'what': 'container', 'id': 'redis', 'status': 'Creating'}, {'what': 'container', 'id': 'old', 'status': 'Removing'},
               {'what': 'network', 'id': 'net', 'status': 'Creating'}, {'what': 'container', 'id': 'x', 'status': 'Waiting'}]
    assert container_changes(actions, ['redis', 'loki']) == ['swag replaced', 'redis created', 'old removed', 'loki restarted']
    assert container_changes(None) == []


def test_stack_deploy_lines_name_the_stacks_without_changes_too():
    report = [{'stack': 'infra', 'changes': ['swag replaced']}, {'stack': 'media', 'changes': []}, {'stack': 'dev', 'changes': []}]
    assert stack_deploy_lines(report) == ['infra: swag replaced', 'no container changed: media, dev']
    assert stack_deploy_lines([]) == stack_deploy_lines(None) == []


def _version_alert(**extra):
    """The fields of tasks/update/report_version.yaml's alert as {name: value}, and whether it is sent."""
    task = yaml.safe_load((ROOT / 'tasks/update/report_version.yaml').read_text())[0]
    variables = dict({'update_failed': False, 'current_version': '6.8.0-90', 'previous_version': '6.8.0-90', '_reboot_reason': '',
                      '_reboot_asked': False}, **extra)
    for name in ('_packages', '_rebooted'):
        variables[name] = render(task['vars'][name], variables)
    fields = render(task['vars']['discord_fields'], variables)
    return {f['name']: f['value'] for f in fields}, render('{{ %s }}' % task['when'], variables)


def test_a_package_update_without_a_new_kernel_is_reported():
    fields, sent = _version_alert(_apt_upgrade={'stdout': APT}, _update_reboot={'rebooted': True},
                                  _reboot_reason='required by package updates')
    assert sent
    assert fields['✅ Version'] == '6.8.0-90 (unchanged)'
    assert fields['Rebooted'] == 'required by package updates'
    assert fields['Packages (3)'].splitlines()[0] == '• curl 8.5.0-2 → 8.5.0-3'


@pytest.mark.parametrize('asked, why', [(True, 'asked for in this run'), (False, 'required by its update')])
def test_a_restart_without_any_update_is_reported_too(asked, why):
    fields, sent = _version_alert(_update_reboot={'rebooted': True}, _reboot_asked=asked)
    assert sent and fields == {'✅ Version': '6.8.0-90 (unchanged)', 'Rebooted': why}


@pytest.mark.parametrize('extra,sent,version', [
    ({}, False, '6.8.0-90 (unchanged)'),
    ({'previous_version': '6.8.0-80'}, True, '6.8.0-80 → 6.8.0-90'),
    ({'previous_version': ''}, True, '6.8.0-90'),
])
def test_the_version_field(extra, sent, version):
    fields, is_sent = _version_alert(**extra)
    assert (fields, bool(is_sent)) == ({'✅ Version': version}, sent)


def test_a_failed_update_does_not_claim_a_new_version():
    fields, sent = _version_alert(update_failed=True, previous_version='6.8.0-80')
    assert sent and fields == {'❌ Version': '6.8.0-80, the update did not finish'}

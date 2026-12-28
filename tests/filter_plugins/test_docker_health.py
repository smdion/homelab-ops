"""filter_plugins/docker_health.py (health CHECK 14): what should run, what does not, and the row."""

import json

import docker_health as dh
import yaml
from conftest import ROOT, as_data, render


def _ps(**states):
    return [json.dumps({'Names': name.replace('_', '-'), 'State': state}) for name, state in states.items()]


def _stack(name, services=None, rc=0):
    return {'item': name, 'rc': rc, 'stdout': json.dumps({'name': name, 'services': services}) if services else ''}


def test_compose_services_that_restart_must_run():
    stacks = [_stack('media', {'plex': {'restart': 'unless-stopped', 'container_name': 'Plex'},
                               'web': {'restart': 'always'},             # no container_name: compose names it media-web-1
                               'job': {'restart': 'no'}, 'once': {}}),
              _stack('broken', rc=1), {'item': 'elsewhere', 'skipped': True}]
    assert dh.docker_not_running(_ps(plex='running', media_web_1='exited'), [], stacks) == [
        'media-web-1 (exited)', 'stack broken (unreadable)']
    assert dh.docker_not_running([], [], stacks[:1]) == ['media-web-1 (missing)', 'Plex (missing)']


def test_declared_and_restarting_containers_must_run():
    assert dh.docker_not_running(_ps(Sonarr='running', old='exited', tool='exited'), ['old=always', 'tool=no', ''],
                                 declared=['sonarr', 'radarr']) == ['old (exited)', 'radarr (missing)']


def test_excluded_containers_are_never_reported():
    declared = ['Plex', 'radarr', 'sonarr']
    exclude = ['plex', 'h1/radarr', 'h2/sonarr']
    assert dh.docker_not_running([], [], declared=declared, exclude=exclude, host='h1') == ['sonarr (missing)']
    assert dh.docker_not_running([], [], declared=declared, exclude=exclude, host='h2') == ['radarr (missing)']


def test_row():
    assert dh.docker_health_row([], [])['value'] == 'ok'
    row = dh.docker_health_row(['c%d (exited)' % n for n in range(12)], ['privoxy'])
    assert row['status'] == 'critical'
    assert row['value'] == 'c0 (exited), c1 (exited), c2 (exited), c3 (exited), c4 (exited) not running, privoxy unhealthy'
    assert row['detail'].startswith('12 not running: c0 (exited), ') and row['detail'].endswith(' | 1 unhealthy: privoxy')
    assert 'c9 ' in row['detail'] and 'c10 ' not in row['detail']
    assert [p['status'] for p in dh.docker_health_row([], ['x'])['parts']] == ['ok', 'critical']


def test_the_check_file_uses_them():
    """The set_fact tasks of CHECK 14, in order, on a probed unRAID host."""
    block = yaml.safe_load((ROOT / 'tasks/health/14_docker_health.yaml').read_text())[0]['block']
    facts = {k: v for t in block for k, v in (t.get('ansible.builtin.set_fact') or {}).items()
             if 'maintenance window' not in v}
    variables = {'inventory_hostname': 'h1.lan', 'health_docker_exclude': ['h1/skipme'], 'host_health_issues': [],
                 'host_definitions': {'h1': {'unraid_containers': ['radarr', 'skipme']}},
                 '_dk_ps': {'stdout_lines': _ps(radarr='exited')}, '_dk_restart': {'stdout_lines': ['radarr=always']},
                 '_dk_stacks': {'skipped': True}, '_unhealthy_raw': {'stdout_lines': []}}
    for name, expr in facts.items():
        variables[name] = as_data(render(expr, variables))
    assert variables['host_health_issues'] == [dh.docker_health_row(['radarr (exited)'], [])]

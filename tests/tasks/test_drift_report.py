"""tasks/monitoring/drift_report.yaml: the shared ending of the weekly drift checks in maintain_weekly_check.yaml.

The real playbook tasks run in ansible-playbook, with the checks replaced by fixed results and notify / log_mariadb
replaced by stubs that write down what they were given.
"""

import json
import shutil

import pytest
import yaml

from test_backup_restore_tasks import Env, ROOT

PLAYBOOK = ROOT / 'maintain_weekly_check.yaml'
PLAY = 'Compare hand-managed systems with the definitions'
CHECKS = ('unifi_client_sync', 'healthchecks_check', 'unraid_catalog_check', 'unraid_settings_check',
          'authentik_check', 'media_settings_check', 'edge_proxy_check')
KEYS = {'notify': ['discord_name', 'discord_operation', 'discord_status', 'discord_detail', 'discord_color',
                   'discord_author', 'discord_fields'],
        'log_mariadb': ['log_table', 'log_application', 'log_hostname', 'log_type', 'log_subtype', 'log_status']}


def results(drift, skipped=False):
    d = ['one thing', 'another'] if drift else []
    return {
        '_unifi_sync': {'drift': d, 'skipped': skipped,
                        'items': [{'key': k, 'action': 'UPDATE'} for k in d] + [{'key': 'fine', 'action': 'OK'}]},
        '_healthchecks': {'drift': d, 'skipped': skipped},
        '_unraid_catalog': {'drift': d}, '_unraid_settings': {'drift': d}, '_media_settings': {'drift': d},
        '_edge_proxy': {'drift': d},
        '_authentik': {'drift': d, 'changes': ['someone changed it'] if drift else []},
    }


def run(tmp_path, facts, task_id='5', broken=(), more=()):
    """Run the play's tasks; `broken` checks cannot be read, `more` tasks follow at the end."""
    env = Env(tmp_path)
    (env.dir / 'tasks').unlink()
    (env.dir / 'tasks' / 'common').mkdir(parents=True)
    (env.dir / 'tasks' / 'monitoring').mkdir()
    shutil.copy(ROOT / 'tasks' / 'monitoring' / 'drift_report.yaml', env.dir / 'tasks' / 'monitoring')
    for name in CHECKS:
        (env.dir / 'tasks' / 'monitoring' / f'{name}.yaml').write_text(yaml.safe_dump(
            [{'name': 'Fail', 'ansible.builtin.fail': {'msg': 'no answer'}}] if name in broken else []))
    for name in ('resolve_semaphore_task', 'clear_attention'):
        (env.dir / 'tasks' / 'common' / f'{name}.yaml').write_text('[]\n')
    out = tmp_path / 'calls.jsonl'
    for name, keys in KEYS.items():
        values = '{{ {' + ', '.join(f"'{k}': {k}" for k in keys) + '} | to_json }}'
        (env.dir / 'tasks' / 'common' / f'{name}.yaml').write_text(yaml.safe_dump([{
            'name': 'write down the call', 'ansible.builtin.lineinfile': {
                'path': str(out), 'create': True, 'insertafter': 'EOF', 'line': name + ' ' + values, 'mode': '0600'}}]))
    tasks = next(p for p in yaml.safe_load(PLAYBOOK.read_text()) if p['name'] == PLAY)['tasks']
    rc, text = env.run([*tasks, *more], play_vars=dict(
        facts, _mon_failures=[], _is_semaphore=bool(task_id), controller_fqdn='controller.example.test',
        semaphore_ext_url='https://semaphore.example.test', discord_color_warning=1, discord_color_failure=2,
        authentik_change_log_days=14))
    assert rc == 0, text
    lines = out.read_text().splitlines() if out.exists() else []
    return [(line.split(' ', 1)[0], json.loads(line.split(' ', 1)[1])) for line in lines]


ROWS = [('UniFi', 'Appliances', 'Client Drift'), ('Healthchecks.io', 'Appliances', 'Check Drift'),
        ('unRAID', 'Servers', 'Catalog Drift'), ('unRAID', 'Servers', 'Settings Drift'),
        ('Authentik', 'Servers', 'Config Drift'), ('App Settings', 'Servers', 'Config Drift'),
        ('NPM', 'Servers', 'Edge Proxy Hosts')]


@pytest.mark.parametrize('drift', [True, False])
def test_every_check_logs_its_row_and_warns_only_on_drift(tmp_path, drift):
    calls = run(tmp_path, results(drift))
    rows = [c for kind, c in calls if kind == 'log_mariadb']
    assert [(r['log_application'], r['log_type'], r['log_subtype']) for r in rows] == ROWS
    assert {r['log_status'] for r in rows} == {'warning' if drift else 'success'}
    alerts = [c for kind, c in calls if kind == 'notify']
    assert [(a['discord_name'], a['discord_operation']) for a in alerts] == ([(n, s) for n, _, s in ROWS] if drift else [])
    for alert in alerts:
        assert alert['discord_detail'].startswith('2 ')
        names = [f['name'] for f in alert['discord_fields']]
        middle = ['Changes in the last 14 days'] if alert['discord_name'] == 'Authentik' else []
        assert names == ['⚠️ Drift', *middle, 'Detail']
        prefix = 'UPDATE ' if alert['discord_name'] == 'UniFi' else ''
        assert alert['discord_fields'][0]['value'] == f'{prefix}one thing\n{prefix}another'


def test_a_skipped_check_logs_nothing(tmp_path):
    rows = [c['log_application'] for kind, c in run(tmp_path, results(False, skipped=True)) if kind == 'log_mariadb']
    assert rows == ['unRAID', 'unRAID', 'Authentik', 'App Settings', 'NPM']


def test_one_that_cannot_be_read_fails_the_run_at_its_end(tmp_path):
    """The others still run, and the last play gets the failure with the system's name."""
    what = yaml.safe_load(PLAYBOOK.read_text())[-1]['tasks'][-1]['vars']['finish_what']
    proof = {'ansible.builtin.assert': {'that': [
        'maintenance_failed | bool', "what == 'Weekly checks; Healthchecks.io: no answer'"]}, 'vars': {'what': what}}
    rows = [c['log_application'] for kind, c in run(tmp_path, results(False), broken=['healthchecks_check'], more=[proof])
            if kind == 'log_mariadb']
    assert rows == [name for name, _, _ in ROWS if name != 'Healthchecks.io']


def test_a_hand_run_does_not_post(tmp_path):
    assert [kind for kind, _ in run(tmp_path, results(True), task_id='')] == ['log_mariadb'] * len(ROWS)

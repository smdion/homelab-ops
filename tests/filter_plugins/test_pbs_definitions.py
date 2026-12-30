"""filter_plugins/pbs_definitions.py against the live PBS shapes (proxmox-backup-manager list output, 2026-12-25)."""

import copy
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
from pbs_definitions import pbs_definitions_plan  # noqa: E402

DESIRED = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'pbs_definitions.yaml').read_text())['pbs_definitions']

LIVE = {
    'datastore': [{'comment': '', 'gc-schedule': 'daily', 'name': 'unraid', 'notification-mode': 'notification-system',
                   'path': '/mnt/unraid'},
                  {'comment': 'Second copy of the VM images, on the Synology', 'name': 'synology',
                   'maintenance-mode': 'offline,message=Synology-is-off', 'path': '/mnt/synology/pbs'}],
    'prune-job': [{'id': 'default-unraid-164d7bba-0083-43b', 'keep-daily': 5, 'keep-monthly': 4, 'keep-weekly': 2,
                   'keep-yearly': 1, 'schedule': 'daily', 'store': 'unraid'},
                  {'comment': 'Started by the weekly offline run', 'disable': True, 'id': 'synology-weekly',
                   'keep-monthly': 6, 'keep-weekly': 4, 'keep-yearly': 1, 'schedule': 'weekly', 'store': 'synology'}],
    'verify-job': [{'id': 'v-c04f038b-cde1', 'ignore-verified': True, 'ns': '', 'outdated-after': 30,
                    'schedule': '2,22:30', 'store': 'unraid'}],
    'sync-job': [{'comment': 'Second copy of every VM image; started by the weekly offline run', 'id': 'synology-weekly',
                  'remote-store': 'unraid', 'remove-vanished': False, 'resync-corrupt': True, 'store': 'synology'}],
    'users': [{'userid': 'root@pam'}],
    'tokens': [{'tokenid': 'root@pam!pdm'}, {'tokenid': 'root@pam!homepage', 'enable': True},
               {'tokenid': 'root@pam!pdm-admin-pdm', 'enable': True}],
    'acl': [{'path': '/', 'ugid': 'root@pam!pdm-admin-pdm', 'roleid': 'Admin', 'propagate': True},
            {'path': '/', 'ugid': 'root@pam!homepage', 'roleid': 'Audit', 'propagate': True},
            {'path': '/', 'ugid': 'root@pam!pdm', 'roleid': 'Audit', 'propagate': True}],
}


def live(**changes):
    out = copy.deepcopy(LIVE)
    out.update(changes)
    return out


def test_live_state_is_in_sync():
    plan = pbs_definitions_plan(DESIRED, LIVE)
    assert plan == {'in_sync': True, 'findings': [], 'report_only': [], 'actions': []}


def test_json_text_is_accepted():
    plan = pbs_definitions_plan(DESIRED, {k: json.dumps(v) for k, v in LIVE.items()})
    assert plan['in_sync']


def test_changed_retention_is_updated():
    state = live()
    state['prune-job'][0]['keep-weekly'] = 3
    plan = pbs_definitions_plan(DESIRED, state)
    assert plan['findings'] == ['prune job default-unraid-164d7bba-0083-43b keep-weekly: 3 (want 2)']
    assert plan['actions'] == [{'label': 'prune job default-unraid-164d7bba-0083-43b (update)',
                                'argv': ['proxmox-backup-manager', 'prune-job', 'update',
                                         'default-unraid-164d7bba-0083-43b', '--keep-weekly', '2']}]
    assert plan['report_only'] == []


def test_extra_live_key_is_deleted_by_an_apply():
    state = live()
    state['prune-job'][0]['keep-hourly'] = 24
    plan = pbs_definitions_plan(DESIRED, state)
    assert plan['actions'][0]['argv'][-2:] == ['--delete', 'keep-hourly']


def test_missing_job_is_created_with_every_key():
    plan = pbs_definitions_plan(DESIRED, live(**{'verify-job': []}))
    argv = plan['actions'][0]['argv']
    assert argv[:4] == ['proxmox-backup-manager', 'verify-job', 'create', 'v-c04f038b-cde1']
    assert argv[4:] == ['--store', 'unraid', '--schedule', '2,22:30', '--ignore-verified', 'true',
                        '--outdated-after', '30']


def test_job_not_defined_is_reported_never_deleted():
    state = live()
    state['sync-job'].append({'id': 's-1', 'store': 'unraid', 'remote': 'x', 'remote-store': 'y'})
    plan = pbs_definitions_plan(DESIRED, state)
    assert plan['actions'] == []
    assert plan['report_only'] == ['sync job s-1: on PBS but not in pbs_definitions (never deleted by Ansible)']


def test_datastore_gc_schedule_is_applied_path_only_reported():
    state = live()
    state['datastore'][0].update({'gc-schedule': 'weekly', 'path': '/mnt/other'})
    plan = pbs_definitions_plan(DESIRED, state)
    assert plan['actions'] == [{'label': 'datastore unraid',
                                'argv': ['proxmox-backup-manager', 'datastore', 'update', 'unraid',
                                         '--gc-schedule', 'daily']}]
    assert plan['report_only'] == ['datastore unraid path: /mnt/other (want /mnt/unraid; never moved by Ansible)']


def test_notification_mode_is_not_compared_here():
    state = live()
    state['datastore'][0]['notification-mode'] = 'legacy-sendmail'
    assert pbs_definitions_plan(DESIRED, state)['in_sync']


def test_missing_datastore_is_report_only():
    plan = pbs_definitions_plan(DESIRED, live(datastore=[]))
    assert plan['actions'] == []
    assert plan['report_only'] == ['datastore %s: missing on PBS (never created by Ansible)' % n
                                   for n in ('unraid', 'synology')]


def test_access_drift_is_report_only():
    state = live()
    state['tokens'].append({'tokenid': 'root@pam!stray'})
    state['acl'][1]['roleid'] = 'Admin'
    plan = pbs_definitions_plan(DESIRED, state)
    assert plan['actions'] == []
    assert not plan['in_sync']
    assert 'access token root@pam!stray: on PBS but not in pbs_definitions' in plan['report_only']
    assert any('root@pam!homepage Admin' in f and 'not in pbs_definitions' in f for f in plan['report_only'])
    assert any('root@pam!homepage Audit' in f and 'missing on PBS' in f for f in plan['report_only'])


def test_empty_comment_and_ns_count_as_unset():
    state = live()
    state['verify-job'][0]['comment'] = ''
    assert pbs_definitions_plan(DESIRED, state)['in_sync']

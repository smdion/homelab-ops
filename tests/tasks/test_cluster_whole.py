"""tasks/pve/assert_cluster_whole.yaml: no cluster node is updated or rebooted while another one is down.

On 2026-12-28 one of three nodes was off: the cluster was still quorate, every Ceph placement group was undersized, and
the weekly update would have rebooted a second node. The samples are that day's answers, shortened, names replaced.
"""

import copy
import json
import sys
from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import PLAYBOOK_BIN, Env, include

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import pve_ha  # noqa: E402

NODES = [{'type': 'cluster', 'name': 'c', 'nodes': 3, 'quorate': 1}] + [
    {'type': 'node', 'name': name, 'online': 1} for name in ('node-a', 'node-b', 'node-c')]
CEPH = {'osdmap': {'num_osds': 3, 'num_up_osds': 3, 'num_in_osds': 3},
        'pgmap': {'num_pgs': 33, 'pgs_by_state': [{'state_name': 'active+clean', 'count': 33}]}}
TASK = 'tasks/pve/assert_cluster_whole.yaml'


def nodes(offline=()):
    return [dict(n, online=0) if n['name'] in offline else n for n in NODES]


def ceph(state='active+clean', **osds):
    out = copy.deepcopy(CEPH)
    out['osdmap'].update(osds)
    out['pgmap']['pgs_by_state'] = [{'state_name': state, 'count': 33}]
    return out


@pytest.mark.parametrize('cluster, storage, expected', [
    (nodes(), ceph(), []),
    (nodes(), None, []),
    (nodes(), ceph('active+clean+scrubbing+deep'), []),
    (nodes(), ceph('active+remapped+backfilling'), []),
    (nodes(['node-c']), None, ['node node-c is offline']),
    (nodes(), ceph(num_in_osds=2), ['2 of 3 Ceph OSDs are in']),
    (nodes(), ceph('active+undersized+degraded'), ['33 Ceph placement groups are active+undersized+degraded']),
    (nodes(), ceph('peering'), ['33 Ceph placement groups are peering']),
    (nodes(['node-c']), ceph('active+undersized+degraded', num_up_osds=2),
     ['node node-c is offline', '2 of 3 Ceph OSDs are up', '33 Ceph placement groups are active+undersized+degraded']),
])
def test_blockers(cluster, storage, expected):
    assert pve_ha.cluster_reboot_blockers(cluster, storage, 'node-a') == expected


@pytest.mark.parametrize('cluster, storage', [({}, None), ([], None), (NODES[:1], None), (NODES, {}), (NODES, {'osdmap': {}})])
def test_an_unexpected_answer_is_never_all_is_well(cluster, storage):
    with pytest.raises((TypeError, ValueError, KeyError)):
        pve_ha.cluster_reboot_blockers(cluster, storage, 'node-a')


@pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')
@pytest.mark.parametrize('cluster, storage, stops_with', [
    (nodes(), ceph(), None),
    (nodes(['node-c']), ceph('active+undersized+degraded', num_up_osds=2), 'node node-c is offline; 2 of 3 Ceph OSDs'),
    (None, ceph(), 'its state cannot be read'),
    (nodes(), None, 'its state cannot be read'),
])
def test_the_task_file(tmp_path, cluster, storage, stops_with):
    """Runs the real file with stand-ins for pvesh and ceph; None = that command fails."""
    env = Env(tmp_path)
    for name, answer in (('pvesh', cluster), ('ceph', storage)):
        stub = env.bin / name
        stub.write_text('#!/bin/sh\n' + ('echo "%s broke" >&2; exit 1\n' % name if answer is None
                                         else "cat <<'EOF'\n%s\nEOF\n" % json.dumps(answer)))
        stub.chmod(0o755)
    rc, out = env.run([include(TASK)], extra={'ansible_facts': {'hostname': 'node-a'},
                                              'pve_cluster_whole_retries': 1, 'pve_cluster_whole_delay': 0})
    if stops_with is None:
        assert rc == 0, out
    else:
        assert rc != 0 and stops_with in ' '.join(out.split()), out


def _names(tasks):
    for task in tasks or []:
        yield task.get('ansible.builtin.include_tasks') or task.get('name')
        for key in ('block', 'rescue', 'always'):
            yield from _names(task.get(key))


def test_checked_before_the_packages_and_before_the_reboot():
    plays = yaml.safe_load((ROOT / 'update_systems.yaml').read_text())
    assert sum(TASK in list(_names(p.get('pre_tasks'))) for p in plays) == 1
    reboot = list(_names(yaml.safe_load((ROOT / 'tasks' / 'update' / 'reboot.yaml').read_text())))
    assert reboot.index(TASK) < reboot.index('Enable PVE node maintenance mode (HA migration)')

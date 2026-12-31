"""tasks/pve/check_cluster_join.yaml: which Proxmox node may join the cluster (build_pve.yaml with cluster_join=yes).

A join replaces the node's /etc/pve and there is no spare node to try it on, so the refusals are run here for real, with
stand-ins for pvesh, qm and pct. The node under test has no cluster config of its own: the machine that runs the tests
is no Proxmox node.
"""
import json

import pytest
from test_backup_restore_tasks import PLAYBOOK_BIN, Env, include

pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')

TASK = 'tasks/pve/check_cluster_join.yaml'
SAY = {'name': 'Say the answer', 'ansible.builtin.debug': {'msg': 'join needed: {{ _join_needed }}'}}


def status(*members, quorate=1):
    return [{'type': 'cluster', 'name': 'c', 'quorate': quorate}] + [{'type': 'node', 'name': m} for m in members]


def check(tmp_path, cluster, guests='', **extra):
    env = Env(tmp_path)
    header = 'VMID NAME\n'
    for name, answer in (('pvesh', json.dumps(cluster)), ('qm', header + guests), ('pct', header)):
        stub = env.bin / name
        stub.write_text(f"#!/bin/sh\ncat <<'EOF'\n{answer.rstrip()}\nEOF\n")
        stub.chmod(0o755)
    rc, out = env.run([include(TASK), SAY], extra={
        'vault_pve_vrrp_password': 'x', '_cluster_master': 'node-a', '_master_host': 'localhost',
        '_master_ip': '192.0.2.1', '_node_short': 'node-d', 'pve_definitions': {}, **extra})
    return rc, ' '.join(out.split())


def test_an_empty_node_may_join(tmp_path):
    rc, out = check(tmp_path, status('node-a', 'node-b'))
    assert rc == 0 and 'join needed: True' in out, out


@pytest.mark.parametrize('cluster, guests, extra, reason', [
    (status('node-a', quorate=0), '', {}, 'is not quorate'),
    (status('node-a'), '100 web\n', {}, 'has 1 guest(s)'),
    (status('node-a', 'node-d'), '', {}, 'stale member'),
    (status('node-a'), '', {'_node_short': 'node-a'}, 'Cluster join refused for node-a'),
    (status('node-a'), '', {'pve_definitions': {'node-d': {'standalone': True}}}, 'Cluster join refused for node-d'),
    (status('node-a'), '', {'_master_ip': ''}, 'Cluster join refused for node-d'),
])
def test_a_node_that_may_not_join_is_refused_with_the_reason(tmp_path, cluster, guests, extra, reason):
    rc, out = check(tmp_path, cluster, guests, **extra)
    assert rc != 0 and reason in out and 'join needed' not in out, out

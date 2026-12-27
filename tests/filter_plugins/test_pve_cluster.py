"""filter_plugins/pve_cluster.py: the PVE cluster report (plan Phase 3 PR 16).

New logic (no Jinja program to compare with). Live inputs are shaped like the PVE API output read on 2026-12-24
(pvesh get / the uri results), with placeholder addresses. The repo case checks that vars/definitions/pve_cluster.yaml
parses into the shape the filter expects.
"""

import copy

import pve_cluster as pc
import yaml
from conftest import ROOT

PBS = '10.0.0.60'
NUT = '10.0.0.17'
HOST_IPS = {'backup': PBS, 'redemption': NUT}
TARGETS = [{'name': 'discord-error'}, {'name': 'discord-warning'}]

DESIRED = {
    'storage': {
        'local': {'type': 'dir', 'path': '/var/lib/vz', 'content': ['images', 'iso', 'rootdir'], 'shared': 0},
        'pbs': {'type': 'pbs', 'datastore': 'unraid', 'server': PBS, 'content': ['backup'],
                'prune-backups': {'keep-all': 1}},
    },
    'backup_job_defaults': {'storage': 'pbs', 'mode': 'snapshot', 'enabled': 1, 'prune-backups': {'keep-all': 1}},
    'backup_jobs': [{'pool': 'production', 'schedule': '01:00'}],
    'options': {'keyboard': 'en-us', 'migration': {'type': 'secure', 'network': '10.0.0.0/24'},
                'crs': {'ha': 'static', 'ha-auto-rebalance': 1}},
    'metric_servers': [], 'ha_rules': [], 'replication': [],
    'firewall': {'enable': 0, 'rules': [], 'groups': [], 'ipsets': [], 'aliases': []},
    'sdn': {'zones': [], 'vnets': []},
    'ceph': {'pools': {'replicated': {'size': 3, 'min_size': 2}},
             'networks': {'public_network': '10.0.2.0/24', 'cluster_network': '10.0.2.0/24'}},
    'access': {
        'realms': {'pam': 'pam', 'authentik': 'openid'},
        'users': ['root@pam', 'api@pam'],
        'groups': {'api-ro': ['api@pam']},
        'custom_roles': ['Full'],
        'acl': [{'path': '/', 'type': 'group', 'ugid': 'api-ro', 'roleid': 'PVEAuditor'}],
        'tokens': {'root@pam!ansible': {'privsep': 0}, 'api@pam!homepage': {'privsep': 1}},
    },
    'notifications': {'endpoints': {'sendmail': {'mail-to-root': {'disable': 1}}},
                      'matchers': {'default-matcher': {'target': ['mail-to-root']}}},
    'standalone': {'s1': {'storage': {'local': {'type': 'dir', 'content': ['backup', 'iso']}},
                          'options': {'keyboard': 'en-us'}}},
}

NODES = {
    'n1': {'node_ip': '10.0.0.10', 'wol_mac': 'aa:bb:cc:dd:ee:01', 'ups': {'mode': 'netclient',
                                                                         'monitor': 'ups@redemption'}},
    's1': {'node_ip': '10.0.0.13', 'standalone': True, 'ups': {'mode': 'none'}},
}


CEPH_CFG = '/nodes/n1/ceph/cfg/value?config-keys=global:public_network%3Bglobal:cluster_network'


def live_cluster():
    return {
        '/storage': [
            {'storage': 'local', 'type': 'dir', 'path': '/var/lib/vz', 'content': 'rootdir,images,iso', 'shared': 0,
             'digest': 'x'},
            {'storage': 'pbs', 'type': 'pbs', 'datastore': 'unraid', 'server': PBS, 'content': 'backup',
             'prune-backups': 'keep-all=1', 'fingerprint': 'ff', 'shared': 1},
        ],
        '/cluster/backup': [
            {'id': 'backup-1', 'type': 'vzdump', 'pool': 'production', 'schedule': '01:00', 'storage': 'pbs',
             'mode': 'snapshot', 'enabled': 1, 'prune-backups': {'keep-all': 1}, 'next-run': 1},
        ],
        '/cluster/backup-info/not-backed-up': [{'vmid': 9000, 'name': 'template', 'type': 'qemu'}],
        '/cluster/options': {'keyboard': 'en-us', 'mac_prefix': 'BC:24:11', 'description': '',
                             'migration': {'type': 'secure', 'network': '10.0.0.0/24'},
                             'crs': {'ha': 'static', 'ha-auto-rebalance': 1, 'ha-rebalance-on-start': 1}},
        '/cluster/metrics/server': [], '/cluster/ha/rules': [], '/cluster/replication': [],
        '/cluster/firewall/options': {'digest': 'x'}, '/cluster/firewall/rules': [],
        '/cluster/firewall/groups': [], '/cluster/firewall/ipset': [], '/cluster/firewall/aliases': [],
        '/cluster/sdn/zones': [], '/cluster/sdn/vnets': [],
        '/access/users': [{'userid': 'root@pam', 'enable': 1}, {'userid': 'api@pam', 'enable': 1}],
        '/access/groups': [{'groupid': 'api-ro', 'users': 'api@pam'}],
        '/access/domains': [{'realm': 'pam', 'type': 'pam'}, {'realm': 'authentik', 'type': 'openid', 'default': 1}],
        '/access/roles': [{'roleid': 'PVEAuditor', 'special': 1}, {'roleid': 'Full', 'special': 0}],
        '/access/acl': [{'path': '/', 'type': 'group', 'ugid': 'api-ro', 'roleid': 'PVEAuditor', 'propagate': 1}],
        '/access/users/root@pam/token': [{'tokenid': 'ansible', 'privsep': 0, 'expire': 0}],
        '/access/users/api@pam/token': [{'tokenid': 'homepage', 'privsep': 1, 'expire': 0}],
        '/cluster/notifications/endpoints/webhook': [{'name': 'discord-error'}, {'name': 'discord-warning'}],
        '/cluster/notifications/endpoints/smtp': [],
        '/cluster/notifications/endpoints/sendmail': [{'name': 'mail-to-root', 'disable': 1}],
        '/cluster/notifications/endpoints/gotify': [],
        '/cluster/notifications/matchers': [
            {'name': 'route-discord-error', 'target': ['discord-error']},
            {'name': 'route-discord-warning', 'target': ['discord-warning']},
            {'name': 'default-matcher', 'target': ['mail-to-root'], 'origin': 'builtin'}],
        '/cluster/resources?type=vm': [{'vmid': 400}, {'vmid': 401}],
        '/nodes/n1/config': {'wakeonlan': 'aa:bb:cc:dd:ee:01'},
        '/nodes/n1/ceph/pool': [{'pool_name': '.mgr', 'size': 3, 'min_size': 2},
                                {'pool_name': 'replicated', 'size': 3, 'min_size': 2}],
        CEPH_CFG: {'global': {'public-network': '10.0.2.0/24', 'cluster-network': '10.0.2.0/24'}},
    }


def live_standalone():
    return {'s1': {'/storage': [{'storage': 'local', 'type': 'dir', 'content': 'iso,backup'}],
                   '/cluster/backup': [{'id': 'b-9', 'type': 'vzdump', 'vmid': '601', 'schedule': 'sun 01:00',
                                        'storage': 'pbs', 'enabled': 1}],
                   '/cluster/options': {'keyboard': 'en-us'}, '/cluster/metrics/server': []}}


def probes():
    return {
        'n1': {'reachable': True, 'lines': ['nut_mode=netclient', 'nut_monitor=ups@%s 1 secondary' % NUT,
                                            'nut_server_answers=%s yes' % NUT, 'nut_monitor_service=active',
                                            'pool=production:400,401', 'pool=hosted:']},
        's1': {'reachable': True, 'lines': ['nut_mode=none', 'nut_monitor_service=inactive']},
    }


HOST_DEFS = {'ct': {'lxc': {'node': 's1'}, 'backup': {'pbs': {'schedule': 'sun 01:00', 'storage': 'pbs'}}}}


def report(desired=None, nodes=None, cluster=None, standalone=None, node_probes=None, host_defs=None, vm_defs=None):
    return pc.pve_cluster_report(
        DESIRED if desired is None else desired, NODES if nodes is None else nodes,
        live_cluster() if cluster is None else cluster, live_standalone() if standalone is None else standalone,
        probes() if node_probes is None else node_probes, HOST_DEFS if host_defs is None else host_defs,
        vm_defs or {}, TARGETS, HOST_IPS)


def test_matching_live_state_is_in_sync():
    r = report()
    assert r['findings'] == []
    assert r['in_sync'] is True
    assert r['notes'] == ['access token root@pam!ansible: privsep 0, so it holds every right of root@pam (#88)']


def test_storage_differences_missing_and_extra():
    live = live_cluster()
    live['/storage'][1]['datastore'] = 'other'
    live['/storage'].append({'storage': 'nfs1', 'type': 'nfs'})
    d = copy.deepcopy(DESIRED)
    d['storage']['local-lvm'] = {'type': 'lvmthin'}
    f = report(desired=d, cluster=live)['sections']['storage']
    assert 'storage pbs datastore: other (want unraid)' in f
    assert 'storage local-lvm: missing' in f
    assert 'storage nfs1: not in pve_cluster.yaml (type nfs)' in f


def test_content_is_a_set_and_property_strings_are_dicts():
    live = live_cluster()
    live['/storage'][0]['content'] = 'iso,rootdir,images'
    assert report(cluster=live)['sections']['storage'] == []


def test_backup_jobs_by_pool():
    live = live_cluster()
    live['/cluster/backup'][0]['schedule'] = '02:00'
    live['/cluster/backup'].append({'id': 'backup-x', 'type': 'vzdump', 'vmid': '999', 'schedule': '04:00'})
    f = report(cluster=live)['sections']['backup_jobs']
    assert f == ['backup job pool production schedule: 02:00 (want 01:00)',
                 'backup job backup-x (vmid 999): not in pve_cluster.yaml']
    live['/cluster/backup'] = []
    assert report(cluster=live)['sections']['backup_jobs'] == ['backup job pool production: no job']


def test_guests_that_should_be_in_a_backup_job():
    defs = {'core': {'vm_id': 400, 'backup': {'pbs': 'pool'}}, 'apps': {'vm_id': '401', 'backup': {'pbs': 'pool'}},
            'runner': {'vm_id': 200, 'backup': {'none': 'disposable'}}, 'plain': {'vm_id': 201}, 'notes': 'text'}
    live = live_cluster()
    live['/cluster/backup-info/not-backed-up'] = [{'vmid': 401}, {'vmid': 200}, {'vmid': 201}, {'vmid': 9000}]
    assert report(cluster=live, vm_defs=defs)['sections']['backup_jobs'] == [
        'backup of apps (vmid 401): in no backup job, hosts.yaml says pbs: pool']
    live['/cluster/backup-info/not-backed-up'] = None
    assert any('could not read /cluster/backup-info' in f for f in report(cluster=live, vm_defs=defs)['findings'])


def test_options_compare_only_listed_keys():
    live = live_cluster()
    live['/cluster/options']['migration'] = {'type': 'secure', 'network': '10.0.0.101/24'}
    assert report(cluster=live)['sections']['options'] == [
        'option migration: network=10.0.0.101/24,type=secure (want network=10.0.0.0/24,type=secure)']


def test_desired_empty_lists_report_live_objects():
    live = live_cluster()
    live['/cluster/metrics/server'] = [{'id': 'influx', 'type': 'influxdb'}]
    live['/cluster/firewall/options'] = {'enable': 1}
    r = report(cluster=live)['sections']
    assert r['metric_servers'] == ['metric servers: 1 live, want none (influx)']
    assert r['firewall'] == ['firewall enable: 1 (want 0)']


def test_access_by_name_and_privsep():
    live = live_cluster()
    live['/access/users'].append({'userid': 'new@pve', 'enable': 1})
    live['/access/groups'][0]['users'] = 'api@pam,new@pve'
    live['/access/acl'].append({'path': '/vms', 'type': 'user', 'ugid': 'new@pve', 'roleid': 'PVEAdmin'})
    live['/access/users/root@pam/token'][0]['privsep'] = 1
    f = report(cluster=live)['sections']['access']
    assert 'access user new@pve: not in pve_cluster.yaml' in f
    assert 'access group api-ro: members api@pam,new@pve (want api@pam)' in f
    assert 'access acl /vms user new@pve PVEAdmin: not in pve_cluster.yaml' in f
    assert 'access token root@pam!ansible privsep: 1 (want 0)' in f


def test_notifications_unlisted_target_and_matcher():
    live = live_cluster()
    live['/cluster/notifications/endpoints/smtp'] = [{'name': 'relay'}]
    live['/cluster/notifications/matchers'].append({'name': 'extra', 'target': ['relay']})
    live['/cluster/notifications/endpoints/webhook'] = [{'name': 'discord-error'}]
    f = report(cluster=live)['sections']['notifications']
    assert 'notification smtp target relay: not in pve_cluster.yaml' in f
    assert 'notification matcher extra: not in pve_cluster.yaml' in f
    assert 'notification webhook target discord-warning: missing (Play 4 creates it)' in f


def test_stale_pool_members():
    p = probes()
    p['n1']['lines'].append('pool=test:400,1300')
    assert report(node_probes=p)['sections']['pools'] == ['pool test: stale members 1300 in user.cfg (no such guest)']


def test_ceph_pool_size_and_dot_pools_ignored():
    live = live_cluster()
    live['/nodes/n1/ceph/pool'][1]['min_size'] = 1
    assert report(cluster=live)['sections']['ceph'] == ['ceph pool replicated min_size: 1 (want 2)']


def test_ceph_networks():
    live = live_cluster()
    live[CEPH_CFG] = {'global': {'public-network': '10.0.0.0/24'}}
    assert report(cluster=live)['sections']['ceph'] == [
        'ceph public_network: 10.0.0.0/24 (want 10.0.2.0/24)', 'ceph cluster_network: absent (want 10.0.2.0/24)']
    live[CEPH_CFG] = None
    assert any('could not read the Ceph networks' in f for f in report(cluster=live)['findings'])


def test_wol_mac():
    live = live_cluster()
    live['/nodes/n1/config'] = {}
    assert 'node n1 wakeonlan: absent (want aa:bb:cc:dd:ee:01)' in report(cluster=live)['sections']['nodes']


def test_ups_undecided_reports_live_without_credentials():
    nodes = copy.deepcopy(NODES)
    nodes['n1']['ups'] = {'mode': None, 'monitor': None}
    p = probes()
    p['n1']['lines'] = ['nut_mode=netclient', 'nut_monitor=Liberty@10.0.0.14 1 slave',
                        'nut_server_answers=10.0.0.14 no', 'nut_monitor_service=active']
    f = report(nodes=nodes, node_probes=p)['sections']['nodes']
    assert f == ['node n1 ups: desired state not set (owner decision pending); live MODE=netclient; nut-monitor '
                 'active; MONITOR Liberty@10.0.0.14 (slave, no host in hosts.yaml; server does not answer)']


def test_ups_wrong_server_and_dead_server():
    p = probes()
    p['n1']['lines'][1] = 'nut_monitor=ups@10.0.0.99 1 secondary'
    assert report(node_probes=p)['sections']['nodes'] == [
        'node n1 ups: MONITOR ups@10.0.0.99 (want ups@redemption = ups@%s)' % NUT]
    p = probes()
    p['n1']['lines'][2] = 'nut_server_answers=%s no' % NUT
    assert report(node_probes=p)['sections']['nodes'] == [
        'node n1 ups: server ups@redemption does not answer on port 3493']


def test_unreachable_node_is_a_finding_not_a_crash():
    p = probes()
    p['n1'] = {'reachable': False, 'lines': []}
    assert report(node_probes=p)['sections']['nodes'] == ['node n1 ups: node unreachable, NUT not read']


def test_failed_reads_are_findings():
    live = live_cluster()
    live['/storage'] = None
    del live['/nodes/n1/config']
    r = report(cluster=live)['sections']
    assert 'storage: could not read /storage' in r['reads']
    assert 'node n1: could not read /nodes/n1/config' in r['reads']
    assert r['storage'] == []


def test_standalone_jobs_follow_guest_declarations():
    s = live_standalone()
    s['s1']['/cluster/backup'].append({'id': 'b-x', 'type': 'vzdump', 'schedule': '02:00', 'storage': 'local'})
    f = report(standalone=s)['sections']['nodes']
    assert f == ['node s1 backup job b-x (02:00, vmid all): no guest in hosts.yaml declares it']
    f = report(host_defs={})['sections']['nodes']
    assert f == ['node s1 backup job b-9 (sun 01:00, vmid 601): no guest in hosts.yaml declares it']


def test_api_reads_and_probes():
    results = [{'item': '/a', 'status': 200, 'json': {'data': [1]}}, {'item': '/b', 'status': 500},
               {'item': {'node': 's1', 'path': '/c'}, 'status': 200, 'json': {'data': {}}}]
    assert pc.pve_api_reads(results) == {'/a': [1], '/b': None, 's1': {'/c': {}}}
    probes_in = [{'item': 'n1.example.lan', 'rc': 0, 'stdout_lines': ['x=1']},
                 {'item': 'n2.example.lan', 'unreachable': True}]
    assert pc.pve_node_probes(probes_in) == {'n1': {'reachable': True, 'lines': ['x=1']},
                                             'n2': {'reachable': False, 'lines': []}}


def test_repo_definitions_shape():
    data = yaml.safe_load((ROOT / 'vars/definitions/pve_cluster.yaml').read_text())
    d = data['pve_cluster']
    assert data['pve_apply'] is False
    assert set(d) >= {'storage', 'backup_jobs', 'options', 'metric_servers', 'ha_rules', 'firewall', 'sdn',
                      'access', 'notifications', 'standalone'}
    assert all('pool' in j and 'schedule' in j for j in d['backup_jobs'])
    hosts = yaml.safe_load((ROOT / 'vars/definitions/hosts.yaml').read_text())['host_model']['hosts']
    nodes = {k: e for k, e in hosts.items() if 'pve_node' in e.get('roles', [])}
    assert all('ups' in e['pve_node'] for e in nodes.values()), 'every PVE node states its NUT client (#81)'
    assert set(d['standalone']) == {k for k, e in nodes.items() if e['pve_node'].get('standalone')}

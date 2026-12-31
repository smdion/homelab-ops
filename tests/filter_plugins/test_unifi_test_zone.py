"""filter_plugins/unifi_test_zone.py: a test network in a shared zone, and the rules as D30 wants them."""

import copy
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
from unifi_test_zone import LAST, unifi_test_zone_findings  # noqa: E402

DOMAINS = yaml.safe_load((ROOT / 'vars' / 'configs' / 'jobs' / 'test_network.yaml').read_text())['test_egress']['allow_domains']
NETWORKS = [{'_id': 'srv', 'name': 'servers', 'vlan': 10}, {'_id': 'tst', 'name': 'test', 'vlan': 1683},
            {'_id': 'iot', 'name': 'iot', 'vlan': 13}]


def rule(name, src, dst, action='ALLOW', index=10000, predefined=False, source=None, enabled=True, protocol='all', **to):
    return {'name': name, 'action': action, 'index': index, 'predefined': predefined, 'enabled': enabled,
            'protocol': protocol, 'source': {'zone_id': src, 'matching_target': 'ANY', **(source or {})},
            'destination': {'zone_id': dst, 'matching_target': 'ANY', 'port_matching_type': 'ANY', **to}}


def defaults(src, zones):
    """The rules UniFi gives a zone: the gateway and the internet open, the rest closed."""
    return [rule('default', src, z['_id'], 'ALLOW' if z['name'] in ('Gateway', 'External') else 'BLOCK', LAST, True)
            for z in zones]


def zones(own):
    out = [{'_id': n, 'name': n, 'network_ids': []} for n in ('Gateway', 'External', 'Internal', 'Server')]
    out[2]['network_ids'] = ['iot']
    out[3]['network_ids'] = ['srv'] if own else ['tst', 'srv']
    return out + ([{'_id': 'Test', 'name': 'Test', 'network_ids': ['tst']}] if own else [])


def wanted():
    z = zones(True)
    port = {'port_matching_type': 'SPECIFIC'}
    return z, defaults('Test', z) + [
        rule('Allow Server to Test', 'Server', 'Test'),
        rule('Allow Test DNS', 'Test', 'Gateway', index=10000, port='53', protocol='tcp_udp', **port),
        rule('Block Test to Gateway', 'Test', 'Gateway', 'BLOCK', 10001),
        rule('Allow Test Downloads', 'Test', 'External', index=10000, port='80,443', protocol='tcp',
             matching_target='WEB', web_domains=list(DOMAINS), **port),
        rule('Block Test to Internet', 'Test', 'External', 'BLOCK', 10001)]


def find(z, p):
    return unifi_test_zone_findings(p, z, NETWORKS, 1683, DOMAINS)


def without(name):
    z, p = wanted()
    return find(z, [r for r in p if r['name'] != name])


def test_the_wanted_rules_leave_nothing_to_say():
    assert find(*wanted()) == []


def test_a_test_network_in_a_shared_zone_gets_every_way_out_named():
    z = zones(False)
    test_net = {'matching_target': 'NETWORK', 'network_ids': ['tst']}
    text = '\n'.join(find(z, defaults('Server', z) + [
        rule('Allow Shared', 'Server', 'Internal', matching_target='NETWORK', network_ids=['iot']),
        rule('Allow Server to Test', 'Server', 'Server', source={'matching_target': 'NETWORK', 'network_ids': ['srv']},
             matching_target='NETWORK', network_ids=['tst']),
        rule('Allow Exception', 'Server', 'Server', source=test_net, port_matching_type='OBJECT')]))
    assert 'shares the zone Server with servers' in text
    assert 'reach Internal: the rule "Allow Shared"' in text
    assert 'the rule "Allow Exception"' in text
    assert 'reach External: nothing blocks it' in text and 'reach Gateway: nothing blocks it' in text
    assert '"Allow Server to Test"' not in text       # its source is the servers' own network


def test_each_missing_rule_is_named():
    assert without('Block Test to Internet') == ['A test VM can reach External: nothing blocks it']
    assert without('Block Test to Gateway') == ['A test VM can reach Gateway: nothing blocks it']
    assert 'look up names' in without('Allow Test DNS')[0]
    assert DOMAINS[0] in without('Allow Test Downloads')[0]
    assert 'no job can set one up' in without('Allow Server to Test')[0]


def test_a_switched_off_block_does_not_count():
    z, p = wanted()
    next(r for r in p if r['name'] == 'Block Test to Internet')['enabled'] = False
    assert find(z, p) == ['A test VM can reach External: nothing blocks it']


def test_an_allow_rule_below_the_block_is_harmless_and_above_it_is_not():
    z, p = wanted()
    late = rule('Allow all', 'Test', 'External', index=10005)
    assert find(z, p + [late]) == []
    assert find(z, p + [dict(late, index=9999)])[0] == 'A test VM can reach External: the rule "Allow all" allows it'


def test_the_block_above_the_downloads_rule_is_noticed():
    z, p = wanted()
    p = copy.deepcopy(p)
    next(r for r in p if r['name'] == 'Block Test to Internet')['index'] = 9999
    assert find(z, p) == ['No rule allows, on ports 80 and 443: %s' % ', '.join(sorted(DOMAINS))]


def test_wrong_names_and_ports_in_the_downloads_rule():
    z, p = wanted()
    to = next(r for r in p if r['name'] == 'Allow Test Downloads')['destination']
    to['web_domains'] = DOMAINS[1:] + ['example.com']
    assert find(z, p) == ['The rule "Allow Test Downloads" also allows example.com',
                          'No rule allows, on ports 80 and 443: %s' % DOMAINS[0]]
    to.update(web_domains=list(DOMAINS), port='443')
    assert 'ports 80 and 443' in find(z, p)[0]


def test_no_network_or_no_zone():
    z, p = wanted()
    assert unifi_test_zone_findings(p, z, NETWORKS, 99, DOMAINS) == ['UniFi has no network with VLAN 99']
    assert find(z[:-1], p) == ['The test network is in no firewall zone']


def test_every_image_registry_is_on_the_list():
    """A registry a container uses and the list misses would only show in a rehearsal."""
    known = {'docker.io': 'registry-1.docker.io', 'ghcr.io': 'ghcr.io', 'lscr.io': 'lscr.io'}
    text = (ROOT / 'vars' / 'definitions' / 'generated' / 'container_definitions.yaml').read_text()
    images = [line.split('image:', 1)[1].strip().strip('"\'') for line in text.splitlines()
              if line.strip().startswith('image:')]
    first = {i.split('/')[0] for i in images if '/' in i}
    used = {f for f in first if '.' in f} | {'docker.io'}
    assert len(images) > 40
    assert used <= set(known), 'add the registry and its download hosts to test_network.yaml'
    assert {known[u] for u in used} <= set(DOMAINS)

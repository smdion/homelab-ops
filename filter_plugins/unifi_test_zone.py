"""What a VM on the test network can reach, read from UniFi's own firewall rules (owner decision D30).

UniFi's zone rules are made by hand, so this reads them back and compares them with vars/configs/jobs/test_network.yaml.
Input: the answers of the console's read-only addresses /v2/api/site/default/firewall/zone and /firewall-policies,
and /api/s/default/rest/networkconf. Used by setup_test_network.yaml.
"""

LAST = 2147483647      # the index of a zone pair's default rule
ALLOWED_PORTS = {'80', '443'}


def _side_applies(side, net_id):
    """May this source match a VM of the test network? An address list is counted as yes: better one line too many."""
    if side.get('matching_target') == 'NETWORK':
        return net_id in side.get('network_ids', [])
    return side.get('matching_target') != 'CLIENT'


def _ports(side):
    """The ports of a destination as a set, or None when the rule does not name them itself."""
    if side.get('port_matching_type') != 'SPECIFIC':
        return None
    return {p.strip() for p in str(side.get('port', '')).split(',') if p.strip()}


def _any(rule):
    """A rule for everything: any source port, any destination, any protocol."""
    dst = rule['destination']
    return (dst.get('matching_target', 'ANY') == 'ANY' and dst.get('port_matching_type', 'ANY') == 'ANY'
            and rule.get('protocol', 'all') == 'all' and rule['source'].get('port_matching_type', 'ANY') == 'ANY')


def unifi_test_zone_findings(policies, zones, networks, vlan, allow_domains):
    """Returns a list of sentences, empty when a test VM reaches name lookups and the listed domains and nothing else."""
    names = {n['_id']: n.get('name', n['_id']) for n in networks}
    net = next((n for n in networks if str(n.get('vlan', '')) == str(vlan)), None)
    if net is None:
        return ['UniFi has no network with VLAN %s' % vlan]
    zone = next((z for z in zones if net['_id'] in z.get('network_ids', [])), None)
    if zone is None:
        return ['The test network is in no firewall zone']
    zone_name = {z['_id']: z['name'] for z in zones}

    out = []
    others = [names.get(i, i) for i in zone['network_ids'] if i != net['_id']]
    if others:
        out.append('The test network shares the zone %s with %s, so it gets every rule made for that zone'
                   % (zone['name'], ', '.join(sorted(others))))

    def order(rule):
        return rule.get('index', LAST)

    seen_dns, seen_domains = False, set()
    for target, target_name in sorted(zone_name.items(), key=lambda kv: kv[1]):
        for rule in sorted((p for p in policies if p.get('enabled') and p['source'].get('zone_id') == zone['_id']
                            and p['destination'].get('zone_id') == target), key=order):
            # UniFi's own helper rules: answers to connections somebody else opened, mDNS, invalid packets
            if rule.get('predefined') and order(rule) != LAST:
                continue
            if not _side_applies(rule['source'], net['_id']):
                continue
            dst = rule['destination']
            if rule['action'] != 'ALLOW':
                if _any(rule):
                    break
                continue
            if target == zone['_id'] and dst.get('matching_target') == 'NETWORK' \
                    and dst.get('network_ids') == [net['_id']]:
                continue                                        # test VMs among themselves
            ports = _ports(dst)
            if target_name == 'Gateway' and ports == {'53'}:
                seen_dns = True
                continue
            if target_name == 'External' and dst.get('web_domains') and ports and ports <= ALLOWED_PORTS:
                extra = sorted(set(dst['web_domains']) - set(allow_domains))
                if '443' in ports and '80' in ports:
                    seen_domains |= set(dst['web_domains'])
                if extra:
                    out.append('The rule "%s" also allows %s' % (rule['name'], ', '.join(extra)))
                continue
            out.append('A test VM can reach %s: %s' % (target_name, 'nothing blocks it' if rule.get('predefined')
                                                       else 'the rule "%s" allows it' % rule['name']))
            if _any(rule):
                break

    if not seen_dns:
        out.append('No rule lets a test VM look up names at the gateway (port 53 only)')
    missing = sorted(set(allow_domains) - seen_domains)
    if missing:
        out.append('No rule allows, on ports 80 and 443: %s' % ', '.join(missing))
    if not any(p.get('enabled') and p['action'] == 'ALLOW' and not p.get('predefined')
               and zone_name.get(p['source'].get('zone_id')) == 'Server'
               and p['destination'].get('zone_id') == zone['_id'] for p in policies):
        out.append('No rule lets the servers connect to a test VM, so no job can set one up')
    return out


class FilterModule:
    def filters(self):
        return {'unifi_test_zone_findings': unifi_test_zone_findings}

"""filter_plugins/firewall.py: rules on a host that no definition names. The text is real `ufw show added` output."""

import firewall

ADDED = """Added user rules (see 'ufw status' for running firewall):
ufw allow 22/tcp
ufw allow 3306/tcp
ufw allow 67/udp comment 'netboot_proxy proxyDHCP'
ufw allow from 10.0.0.1 to any port 45876 proto tcp comment 'Beszel hub -> agent'
ufw allow from 10.0.0.0/24 to any port 2049 proto tcp
ufw allow 2456/udp comment 'AMP:World01:GenericModule.App.Ports.$ApplicationPort1'
ufw deny 9000
ufw allow from 192.0.2.7
"""
RULES = [{'port': '67', 'proto': 'udp', 'comment': 'netboot_proxy proxyDHCP'},
         {'port': 45876, 'src': '10.0.0.1', 'comment': 'Beszel hub -> agent'},
         {'port': '2049', 'src': '10.0.0.0/24', 'delete': True}]


def test_only_rules_without_a_definition_are_listed():
    assert firewall.ufw_unnamed_rules(ADDED, RULES, '22') == ['allow 3306/tcp', 'deny 9000', 'allow from 192.0.2.7']


def test_a_rule_in_the_list_must_match_as_a_whole():
    rules = [*RULES, {'port': 3306, 'proto': 'udp'}, {'port': '9000', 'proto': 'any', 'rule': 'deny'}]
    assert firewall.ufw_unnamed_rules(ADDED, rules, 22) == ['allow 3306/tcp', 'allow from 192.0.2.7']


def test_only_containers_outside_the_stacks_with_an_open_port_are_listed():
    lines = ['infra|proxy|0.0.0.0:8181->8181/tcp, [::]:8181->8181/tcp',
             '|trial|0.0.0.0:8081->8080/tcp, [::]:8081->8080/tcp, 9000/tcp',
             'old|left-over|0.0.0.0:5000-5002->5000-5002/udp',
             '|local-only|127.0.0.1:9100->9100/tcp, [::1]:9100->9100/tcp',
             '|closed|8080/tcp', '|none|']
    assert firewall.docker_unnamed_ports(lines, ['infra']) == ['left-over (5000-5002/udp)', 'trial (8081/tcp)']


def test_a_host_without_rules_has_nothing_to_report():
    assert firewall.ufw_unnamed_rules('(None)', RULES, 22) == firewall.ufw_unnamed_rules('', [], 22) == []

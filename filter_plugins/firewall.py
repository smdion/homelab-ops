"""What is open on a host but in no definition: firewall rules (roles/firewall) and ports of containers. Both are reported
by maintain_host_config.yaml. Two lists, because Docker opens its ports itself: they never show in UFW's rules, and a UFW
rule does not close them.

Pure Python with no Ansible imports.

Usage (Ansible):
    {{ ufw_show_added.stdout | ufw_unnamed_rules(firewall_rules, firewall_ssh_port) }}   ["allow 3306/tcp", ...]
    {{ docker_ps.stdout_lines | docker_unnamed_ports(host_stacks) }}                     ["name (8081/tcp)", ...]
"""

import re

# AMP opens and closes the ports of its game servers itself and marks each rule with this comment.
OWN_RULES = ("AMP:",)


def _text(rule):
    """A rule of the role's list the way `ufw show added` writes it, without its comment."""
    action, port, proto = rule.get('rule', 'allow'), str(rule['port']), rule.get('proto', 'tcp')
    if rule.get('src'):
        text = '%s from %s to any port %s' % (action, rule['src'], port)
        return text if proto == 'any' else text + ' proto ' + proto
    return '%s %s' % (action, port if proto == 'any' else '%s/%s' % (port, proto))


def ufw_unnamed_rules(added, rules, ssh_port):
    """The rules in the output of `ufw show added` that are neither in the list nor the SSH rule nor AMP's own.

    A rule with delete: true counts as named: the role removes it, and says so.
    """
    named = {_text(r) for r in rules} | {_text({'port': ssh_port})}
    out = []
    for line in str(added).splitlines():
        found = re.match(r"ufw (?P<rule>.+?)(?: comment '(?P<comment>.*)')?$", line.strip())
        if found and found['rule'] not in named and not (found['comment'] or '').startswith(OWN_RULES):
            out.append(found['rule'])
    return out


def docker_unnamed_ports(lines, stacks):
    """["name (8081/tcp)", ...]: running containers that belong to none of the stacks and open a port to the network.

    lines  "<compose project>|<name>|<ports>" of `docker ps`; the project of a stack is its name, and empty for a container
           started by hand. A port bound to 127.0.0.1 is not open to the network.
    """
    out = []
    for line in lines:
        project, name, ports = line.split('|', 2)
        found = re.findall(r'(\S+):([\d-]+)->\S*?/(\w+)', ports)
        opened = sorted({'%s/%s' % (port, proto) for address, port, proto in found
                         if address not in ('127.0.0.1', '[::1]')})
        if opened and project not in stacks:
            out.append('%s (%s)' % (name, ', '.join(opened)))
    return sorted(out)


class FilterModule(object):
    def filters(self):
        return {'ufw_unnamed_rules': ufw_unnamed_rules, 'docker_unnamed_ports': docker_unnamed_ports}

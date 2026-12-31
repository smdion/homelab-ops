"""A play that targets stack_<name> configures the one host that runs the stack. Ansible reports success for a group that is
unknown or empty, and would run on both hosts if two had the stack: neither may reach main."""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
HOSTS = yaml.safe_load((ROOT / 'vars/definitions/hosts.yaml').read_text())['host_model']['hosts']


def test_a_stack_group_used_by_a_play_is_one_host():
    used = {}
    for path in [*ROOT.glob('*.yaml'), *ROOT.glob('vars/configs/apps/*.yaml')]:   # configs: app_config.hosts
        for group in re.findall(r"""(?:^  hosts: .*?\b|groups\[['"])stack_(\w+)""", path.read_text(), re.M):
            used.setdefault(group, set()).add(path.name)
    assert used
    for stack, playbooks in used.items():
        hosts = [k for k, h in HOSTS.items() if stack in (h.get('docker_stacks') or {}).get('stacks', [])]
        assert len(hosts) == 1, (stack, hosts, sorted(playbooks))


def test_every_stack_name_can_be_a_group_name():
    """Ansible takes no - in a group name (stack_<name>, inventory_plugins/homelab_definitions.py)."""
    stacks = {s for h in HOSTS.values() for s in (h.get('docker_stacks') or {}).get('stacks', [])}
    assert stacks and [s for s in sorted(stacks) if not re.fullmatch(r'[a-z][a-z0-9_]*', s)] == []

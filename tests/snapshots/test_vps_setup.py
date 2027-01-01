"""The VPS goes through the same roles as a VM (roadmap H3), minus what must not happen on a public machine.

Read from the recorded setup of every machine (tests/snapshots/host_steps, kept up to date by scripts/gen_host_steps.py), so this
checks what would really run and not how it is written.
"""

import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import definitions  # noqa: E402

STEPS = ROOT / 'tests/snapshots/host_steps'


def steps(host):
    return (STEPS / f'{host}.txt').read_text()


def test_the_vps_gets_the_ssh_hardening_and_the_update_policy():
    for path in ('/etc/ssh/sshd_config.d/10-homelab.conf', '/etc/apt/apt.conf.d/52homelab-unattended-upgrades'):
        assert f'dest={path}' in steps('vps') and f'dest={path}' in steps('apps')


def test_the_vps_sends_no_logs_over_the_internet():
    assert 'rsyslog' in steps('apps')
    assert 'rsyslog' not in steps('vps')
    # The weekly OS run calls the logs entry point by itself: the switch is in there, not at a caller.
    tasks = yaml.safe_load((ROOT / 'roles/base/tasks/logs.yaml').read_text())
    assert [t.get('when') for t in tasks] == ['base_send_logs']


def test_the_vps_gets_nothing_that_listens_on_a_public_address_and_keeps_its_docker():
    assert not re.search(r'avahi|nfs-common|docker\.io|qemu-guest-agent', steps('vps'))
    assert 'docker-ce' in steps('vps')


def test_only_the_vps_uses_dockers_own_package_source():
    assert 'https://download.docker.com/linux/ubuntu noble stable' in steps('vps')
    assert 'download.docker.com' not in steps('apps')


def test_watchtower_asks_for_an_api_version_docker_29_still_answers():
    containers = definitions.load()['container_definitions']
    major, minor = containers['watchtower']['compose']['environment']['DOCKER_API_VERSION'].split('.')
    assert (int(major), int(minor)) >= (1, 44)


def test_the_firewall_of_the_vps_is_left_alone():
    assert 'ufw' in steps('apps')
    assert 'ufw' not in steps('vps')      # the firewall role would open SSH to everybody


def test_a_proxmox_node_gets_no_guest_setup():
    for node in ('homeone', 'sentinel', 'backup', 'pdm'):
        assert 'unattended-upgrades' not in steps(node)


def test_the_bouncer_masquerades_for_core_only():
    task = next(t for t in yaml.safe_load((ROOT / 'roles/crowdsec_bouncer/tasks/main.yaml').read_text())
                if t['name'].startswith('Let the tunnel'))
    line = task['ansible.builtin.lineinfile']['line']
    assert '-s {{ crowdsec_bouncer_bridge_address }}/32 -d {{ crowdsec_bouncer_lapi_address }}/32 -j MASQUERADE' in line

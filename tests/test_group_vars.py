"""How update_systems.yaml updates each host and backup_hosts.yaml backs it up comes from group_vars. Checked on the real
inventory: a host in a group the update templates target must say how it is updated, or its run would report success and
upgrade nothing; and a host with the wrong backup kind would be archived as a plain folder."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
KERNEL = "uname -r | sed 's/-generic//'"
PVE = "pveversion | awk -F'/' '{print $2}'"
# group -> (update_engine, update_apt_upgrade, update_version_cmd)
EXPECTED = {
    'ubuntu': ('apt', None, KERNEL),
    'ledgr_runners': ('apt', None, KERNEL),
    'debian': ('apt', None, 'cat /etc/debian_version'),
    'pve': ('apt', 'full', PVE),
    'pve_standalone': ('apt', 'full', PVE),
    'pbs': ('apt', 'full', "dpkg-query -W -f='${Version}' proxmox-backup-server"),
    'pdm': ('apt', 'full', "dpkg-query -W -f='${Version}' proxmox-datacenter-manager 2>/dev/null || echo unknown"),
    'pikvm': ('pikvm', None, "pacman -Q | grep 'kvmd ' | cut -c 6-"),
}
# The groups with a backup_kind of their own, which is the group's name. Every other host has `host`.
BACKUP_KINDS = ('docker_stacks', 'amp', 'unraid', 'unifi_network', 'unifi_protect', 'pbs', 'pikvm')


@pytest.fixture(scope='module')
def inventory(tmp_path_factory):
    """ansible-inventory --list of the repo's inventory and group_vars, with the example vault file."""
    tree = tmp_path_factory.mktemp('inv') / 'repo'
    skip = shutil.ignore_patterns('.git', 'future', 'secrets.yaml', '.venv', '__pycache__')
    for name in ('ansible.cfg', 'inventory.yaml', 'inventory_plugins', 'filter_plugins', 'group_vars', 'vars'):
        source = ROOT / name
        if source.is_dir():
            shutil.copytree(source, tree / name, symlinks=True, ignore=skip)
        else:
            tree.mkdir(exist_ok=True)
            shutil.copy(source, tree / name)
    shutil.copy(ROOT / 'vars/secrets.yaml.example', tree / 'vars/secrets.yaml')
    env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}
    run = subprocess.run(['ansible-inventory', '-i', 'inventory.yaml', '--list'], cwd=tree, env=env, text=True,
                         capture_output=True)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_every_updated_host_has_its_engine_and_version_command(inventory):
    hostvars = inventory['_meta']['hostvars']
    for group, expected in EXPECTED.items():
        hosts = inventory[group]['hosts']
        assert hosts, group
        for host in hosts:
            got = tuple(hostvars[host].get(k) for k in ('update_engine', 'update_apt_upgrade', 'update_version_cmd'))
            assert got == expected, (group, host)


def test_no_other_host_gets_an_os_update(inventory):
    known = {h for group in EXPECTED for h in inventory[group]['hosts']}
    others = {h: v['update_engine'] for h, v in inventory['_meta']['hostvars'].items()
              if h not in known and 'update_engine' in v}
    assert not others


def test_every_host_has_the_backup_kind_of_its_group(inventory):
    expected = {h: 'host' for h in inventory['_meta']['hostvars']}
    for group in BACKUP_KINDS:
        assert inventory[group]['hosts'], group
        for host in inventory[group]['hosts']:
            assert expected[host] == 'host', f'{host} is in two groups with a backup kind'
            expected[host] = group
    assert {h: v['backup_kind'] for h, v in inventory['_meta']['hostvars'].items()} == expected


def test_docker_run_is_only_unraid(inventory):
    """backup_hosts.yaml handles the docker_run hosts under the kind unraid."""
    assert set(inventory['docker_run']['hosts']) == set(inventory['unraid']['hosts'])


def test_backup_hosts_knows_exactly_these_kinds():
    text = (ROOT / 'backup_hosts.yaml').read_text()
    used = set()
    for test in re.findall(r"backup_kind (?:==|!=|not in|in) (\[[^\]]*\]|'[a-z_]+')", text):
        used |= set(re.findall(r"'([a-z_]+)'", test))
    assert used == set(BACKUP_KINDS)


def test_only_amp_has_a_software_version(inventory):
    hosts = {h for h, v in inventory['_meta']['hostvars'].items() if 'update_software_version_cmd' in v}
    assert hosts == set(inventory['amp']['hosts'])
    # the pattern has to survive YAML quoting: run its sed part on what ampinstmgr prints
    command = inventory['_meta']['hostvars'][hosts.pop()]['update_software_version_cmd'].split('|', 1)[1]
    out = subprocess.run(['sh', '-c', command], input='AMP Instance Manager v2.6.1.4 built today\n', text=True,
                         capture_output=True, check=True).stdout
    assert out == 'v2.6.1\n'

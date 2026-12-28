"""How update_systems.yaml updates each host comes from group_vars. Checked on the real inventory: a host in a group the
update templates target must say how it is updated, or its run would report success and upgrade nothing."""
import json
import os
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


def test_only_amp_has_a_software_version(inventory):
    hosts = {h for h, v in inventory['_meta']['hostvars'].items() if 'update_software_version_cmd' in v}
    assert hosts == set(inventory['amp']['hosts'])
    # the pattern has to survive YAML quoting: run its sed part on what ampinstmgr prints
    command = inventory['_meta']['hostvars'][hosts.pop()]['update_software_version_cmd'].split('|', 1)[1]
    out = subprocess.run(['sh', '-c', command], input='AMP Instance Manager v2.6.1.4 built today\n', text=True,
                         capture_output=True, check=True).stdout
    assert out == 'v2.6.1\n'

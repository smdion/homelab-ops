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
def repo(tmp_path_factory):
    """A copy of the repo's inventory, variables and tasks, with the example vault file. call it: (program, *args)."""
    tree = tmp_path_factory.mktemp('inv') / 'repo'
    skip = shutil.ignore_patterns('.git', 'future', 'secrets.yaml', '.venv', '__pycache__')
    for name in ('ansible.cfg', 'inventory.yaml', 'inventory_plugins', 'filter_plugins', 'group_vars', 'vars', 'tasks'):
        source = ROOT / name
        if source.is_dir():
            shutil.copytree(source, tree / name, symlinks=True, ignore=skip)
        else:
            tree.mkdir(exist_ok=True)
            shutil.copy(source, tree / name)
    shutil.copy(ROOT / 'vars/secrets.yaml.example', tree / 'vars/secrets.yaml')
    env = {k: v for k, v in os.environ.items() if not k.startswith('ANSIBLE_')}

    def call(program, *args):
        run = subprocess.run([program, '-i', 'inventory.yaml', *args], cwd=tree, env=env, text=True, capture_output=True)
        assert run.returncode == 0, run.stdout + run.stderr
        return run.stdout
    call.tree = tree
    return call


@pytest.fixture(scope='module')
def inventory(repo):
    return json.loads(repo('ansible-inventory', '--list'))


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


def test_host_stacks_of_real_and_added_hosts(repo, inventory):
    """A host of the model has its own stacks, over the empty default. A test VM added during the run has none until
    resolve_scope gives it a role; then it has the role's. stack_assignments, for questions about other hosts, agrees."""
    (repo.tree / 'play.yaml').write_text('''
- hosts: localhost
  gather_facts: false
  tasks:
    - ansible.builtin.add_host: {name: dr-test, groups: docker_stacks, ansible_connection: local}
- hosts: docker_stacks:amp:localhost
  gather_facts: false
  vars_files: [vars/configs/docker_stacks.yaml]
  tasks:
    - ansible.builtin.set_fact: {before: "{{ host_stacks }}"}
    - ansible.builtin.include_tasks: tasks/common/resolve_scope.yaml
      vars: {role: core}
      when: inventory_hostname == 'dr-test'
    - ansible.builtin.copy:
        dest: "{{ playbook_dir }}/out-{{ inventory_hostname }}.json"
        content: "{{ {'before': before, 'after': host_stacks, 'global': stack_assignments[inventory_hostname] | default([])} | to_json }}"
      delegate_to: localhost
      connection: local
''')
    repo('ansible-playbook', 'play.yaml')
    out = {p.name[4:-5]: json.loads(p.read_text()) for p in repo.tree.glob('out-*.json')}
    core = next(h for h in inventory['core']['hosts'])
    assert out[core]['after'] and out[core]['before'] == out[core]['after']
    assert out['dr-test'] == {'before': [], 'after': out[core]['after'], 'global': out[core]['after']}
    assert out['localhost']['after'] == out[inventory['amp']['hosts'][0]]['after'] == []
    assert set(out) == {*inventory['docker_stacks']['hosts'], *inventory['amp']['hosts'], 'dr-test', 'localhost'}
    for host, seen in out.items():
        assert seen['after'] == seen['global'], host


def test_only_amp_has_a_software_version(inventory):
    hosts = {h for h, v in inventory['_meta']['hostvars'].items() if 'update_software_version_cmd' in v}
    assert hosts == set(inventory['amp']['hosts'])
    # the pattern has to survive YAML quoting: run its sed part on what ampinstmgr prints
    command = inventory['_meta']['hostvars'][hosts.pop()]['update_software_version_cmd'].split('|', 1)[1]
    out = subprocess.run(['sh', '-c', command], input='AMP Instance Manager v2.6.1.4 built today\n', text=True,
                         capture_output=True, check=True).stdout
    assert out == 'v2.6.1\n'

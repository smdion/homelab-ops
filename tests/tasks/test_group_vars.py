"""How update_systems.yaml updates each host and backup_hosts.yaml backs it up comes from group_vars. Checked on the real
inventory: a host in a group the update templates target must say how it is updated, or its run would report success and
upgrade nothing; and a host with the wrong backup kind would be archived as a plain folder."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import gen_host_steps  # noqa: E402  (after the path insert)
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


def _update_templates():
    """name -> the extra vars Semaphore gives it: its environment, then its arguments."""
    registry = yaml.safe_load((ROOT / 'vars/configs/semaphore_templates.yaml').read_text())
    environments = {e['name']: e['json'] for e in registry['semaphore_environments']}
    for template in registry['semaphore_templates']:
        if template['playbook'] == 'update_systems.yaml':
            args = ' '.join(json.loads(template.get('arguments') or '[]'))
            yield template['name'], {**environments[template['environment']], **dict(re.findall(r'(\w+)=(\S+)', args))}


def test_every_update_template_finds_an_engine_for_every_host(repo, inventory):
    """The playbook's own expressions, for each template's own hosts. A group without an engine for the scope has none."""
    play = next(p for p in yaml.safe_load((ROOT / 'update_systems.yaml').read_text()) if 'vars_files' in p)
    out = repo.tree / 'engines'
    out.mkdir()
    task = {'ansible.builtin.copy': {
        'dest': str(out) + '/{{ job }}-{{ inventory_hostname }}.json',
        'content': "{{ {'engine': _update_engine, 'report': _update_report, 'version': "
                   "(update_version_cmd if _version_scope == 'os' else update_software_version_cmd) is defined} | to_json }}"}}
    jobs = dict(_update_templates())
    jobs['no engine'] = {'hosts_variable': 'docker_stacks', 'update_scope': 'software'}
    plays = [{'hosts': extra['hosts_variable'], 'gather_facts': False, 'connection': 'local',
              'vars': {**play['vars'], **extra, 'job': name.replace('/', '-')}, 'tasks': [task]}
             for name, extra in jobs.items()]
    (repo.tree / 'engines.yaml').write_text(yaml.safe_dump(plays, sort_keys=False))
    repo('ansible-playbook', 'engines.yaml')

    seen = {}
    for name, extra in jobs.items():
        hosts = {h for group in extra['hosts_variable'].split(':') for h in _hosts(inventory, group)}
        assert hosts, name
        results = [json.loads((out / f'{name}-{h}.json').read_text()) for h in hosts]
        seen[name] = {(r['engine'], r['report']) for r in results}
        assert all(r['version'] for r in results if r['report'] == 'version' and r['engine']), name
    assert seen.pop('no engine') <= {('', 'version'), ('amp', 'version')}
    assert seen == {
        'Update — AMP [Instances]': {('amp', 'version')},
        'Update — Docker [Containers] ▾': {('docker_run', 'docker'), ('docker_stacks', 'docker')},
        'Update — PiKVM [Appliance] ▾': {('pikvm', 'version')},
        'Update — Proxmox [OS] ▾': {('apt', 'version')},
        'Update — Ubuntu [OS] ▾': {('apt', 'version')},
        'Update — unRAID [Plugins] ▾': {('unraid_plugins', 'plugins')},
    }
    for engine, report in set().union(*seen.values()):
        assert (ROOT / f'tasks/update/{engine}.yaml').is_file()
        assert (ROOT / f'tasks/update/report_{report}.yaml').is_file()


@pytest.mark.parametrize('name, first, last', [
    ('Update — Docker [Containers] ▾', 'docker_run', 'docker_stacks'),
    ('Update — Ubuntu [OS] ▾', 'ubuntu', 'ledgr_runners'),     # a runner can wait for hours
])
def test_the_weekly_updates_go_in_order_and_leave_dev_out(repo, inventory, name, first, last):
    registry = yaml.safe_load((ROOT / 'vars/configs/semaphore_templates.yaml').read_text())
    template = next(t for t in registry['semaphore_templates'] if t['name'] == name)
    pattern = dict(_update_templates())[name]['hosts_variable']
    # `ansible`, because the --list-hosts of ansible-playbook has no order
    here, targets = (re.findall(r'^    (\S+)$', repo('ansible', hosts, '--list-hosts', *json.loads(template['arguments'])), re.M)
                     for hosts in ('localhost', pattern))
    assert here == ['localhost']      # the parked check and the on-demand VMs need it
    dev = set(inventory['dev']['hosts'])
    assert dev and not dev & set(targets)
    wanted = {h for group in pattern.split(':') for h in _hosts(inventory, group)}
    assert set(targets) == wanted - dev
    assert targets[0] in inventory[first]['hosts'] and targets[-1] in inventory[last]['hosts']
    kinds = [h in inventory[last]['hosts'] for h in targets]
    assert kinds == sorted(kinds)     # the last group only after all others


def test_only_an_update_job_updates(repo, inventory):
    """config_file=docker_stacks is the backup job: its scope would be the OS, so update_systems.yaml refuses it."""
    text = (ROOT / 'update_systems.yaml').read_text()
    assert text.index('that: update_name is defined') < text.index('Run the update engine of this host')
    play = next(p for p in yaml.safe_load(text) if 'vars_files' in p)
    host = inventory['docker_stacks']['hosts'][0]
    for hosts_variable, extra, expected in [('docker_stacks', {}, 'docker docker yes'),
                                            ('docker_stacks', {'config_file': 'docker_stacks'}, 'docker_stacks os no')]:
        (repo.tree / 'guard.yaml').write_text(yaml.safe_dump([{
            'hosts': host, 'gather_facts': False, 'connection': 'local', 'vars_files': play['vars_files'],
            'vars': {**play['vars'], 'hosts_variable': hosts_variable, **extra},
            'tasks': [{'ansible.builtin.debug': {
                'msg': "SEEN {{ config_file }} {{ _version_scope }} {{ 'yes' if update_name is defined else 'no' }}"}}]}]))
        assert f'SEEN {expected}' in repo('ansible-playbook', 'guard.yaml')


def _hosts(inventory, group):
    entry = inventory[group]
    return {*entry.get('hosts', []), *(h for child in entry.get('children', []) for h in _hosts(inventory, child))}


def test_every_host_has_the_backup_kind_of_its_group(inventory):
    expected = {h: 'host' for h in inventory['_meta']['hostvars']}
    for group in BACKUP_KINDS:
        assert inventory[group]['hosts'], group
        for host in inventory[group]['hosts']:
            assert expected[host] == 'host', f'{host} is in two groups with a backup kind'
            expected[host] = group
    assert {h: v['backup_kind'] for h, v in inventory['_meta']['hostvars'].items()} == expected


def test_platforms_have_their_settings_in_group_vars(inventory):
    """One backup and one update job each, so no file in vars/configs: the names and labels their rows and files carry."""
    want = {
        'pve': ('proxmox', 'PVE', 'Config', 'Proxmox', 'PVE'),
        'pve_standalone': ('proxmox', 'Proxmox', 'Config', 'Proxmox', 'PVE'),
        'pbs': ('proxmox', 'PBS', 'Config', 'Proxmox', 'PBS'),
        'pdm': ('proxmox', 'Proxmox', 'Config', 'Proxmox', 'PVE'),
        'pikvm': ('pikvm', 'PiKVM', 'Config', 'PiKVM', 'KVM'),
        'unifi_network': ('unifi_network', 'Unifi Network', 'Config', None, None),
        'unifi_protect': ('unifi_protect', 'Unifi Protect', 'Config', None, None),
        'amp': ('amp', 'AMP', 'Config', 'AMP', 'Game Server'),
    }
    hostvars = inventory['_meta']['hostvars']
    keys = ('platform_config', 'backup_name', 'backup_subtype', 'update_name', 'update_subtype')
    for group, expected in want.items():
        for host in inventory[group]['hosts']:
            seen = [hostvars[host].get(k) for k in keys]     # the line of group_vars/all: not set for this group
            assert tuple(None if v == '{{ platform_job.%s }}' % k else v for k, v in zip(keys, seen)) == expected, (group, host)
            assert hostvars[host]['backup_type'] == ('Servers' if group == 'amp' else 'Appliances'), host
            # a file of that name (PiKVM's app config; a job's settings) would win over group_vars: no setting in both
            for folder in ('apps', 'jobs'):
                path = ROOT / 'vars/configs' / folder / f"{hostvars[host]['platform_config']}.yaml"
                settings = yaml.safe_load(path.read_text()) if path.exists() else {}
                assert not settings.keys() & hostvars[host].keys(), path.name
    known = {h for group in want for h in inventory[group]['hosts']}
    assert {h for h, v in hostvars.items() if 'platform_config' in v} == known


@pytest.mark.parametrize('group, config_file, accepted', [
    ('pikvm', 'pikvm', True),
    ('pbs', 'proxmox', True),
    ('pbs', 'pbs', False),              # hosts_variable=pbs without config_file: the backup would be named "pbs"
    ('unraid', 'unraid_os', True),
    ('unraid', 'unraid_oss', False),
    ('unraid', 'synology', True),       # the offline backup's own file, on the same host
    ('amp', 'amp', True),
    ('amp', 'ubuntu_os', True),         # the update of the VM's OS has its own file
    ('docker_stacks', 'docker_stacks', True),
    ('amp', 'docker_run', False),       # another platform's job
    ('amp', 'docker_stacks', False),
])
def test_config_file_must_name_settings_that_exist(repo, inventory, group, config_file, accepted):
    host = next(iter(inventory[group]['hosts']))
    (repo.tree / 'assert.yaml').write_text('''
- hosts: %s
  gather_facts: false
  connection: local
  tasks:
    - block:
        - ansible.builtin.include_tasks: tasks/common/assert_config_file.yaml
        - ansible.builtin.debug: {msg: "CONFIG ACCEPTED"}
      rescue:
        - ansible.builtin.debug: {msg: "CONFIG REFUSED {{ ansible_failed_result.msg }}"}
''' % host)
    out = repo('ansible-playbook', 'assert.yaml', '-e', f'config_file={config_file}')
    assert ('CONFIG ACCEPTED' in out) is accepted, out
    assert (f"CONFIG REFUSED config_file '{config_file}' names no settings" in out) is not accepted, out


JOB_KEYS = ('src_raw_files', 'backup_name', 'backup_subtype', 'update_name', 'update_subtype', 'update_delay_days')


@pytest.mark.parametrize('group, play_vars, expected', [
    ('unraid', {'config_file': 'docker_run'}, (['/mnt/user/appdata'], 'Docker', 'Appdata', None, None, None)),
    ('unraid', {'config_file': 'unraid_os'}, (['/boot'], 'unRAID', 'Config', None, None, None)),
    ('unraid', {'config_file': 'unraid_plugins'}, (None, None, None, 'Plugins', 'Plugin', 0)),
    ('unraid', {}, (None,) * 6),                                           # a play that runs no job
    # backup_offsite.yaml, which names itself
    ('unraid', {'backup_name': 'B2', 'backup_subtype': 'Offsite'}, (None, 'B2', 'Offsite', None, None, None)),
    ('docker_stacks', {'config_file': 'docker_stacks'}, (['/opt'], 'Docker', 'Appdata', None, None, None)),
    ('docker_stacks', {'config_file': 'docker'}, (None,) * 6),             # the updates: the file has the settings
    ('docker_stacks', {'config_file': 'ubuntu_os'}, (None,) * 6),
    ('ledgr_runners', {'config_file': 'docker_stacks'}, (None,) * 6),      # a host without jobs
])
def test_a_job_has_its_own_settings_and_no_others(repo, inventory, group, play_vars, expected):
    """None: undefined, as `is defined` and default() see it."""
    host = inventory[group]['hosts'][0]
    checks = ', '.join(f"'{k}': {k} if {k} is defined else none, 'default_{k}': {k} | default('unset')" for k in JOB_KEYS)
    (repo.tree / 'job.yaml').write_text('''
- hosts: %s
  gather_facts: false
  connection: local
  vars: %s
  tasks:
    - ansible.builtin.copy:
        dest: "{{ playbook_dir }}/job.json"
        content: "{{ {%s, 'tmp': backup_tmp_dir, 'type': backup_type} | to_json }}"
''' % (host, json.dumps(play_vars), checks))
    repo('ansible-playbook', 'job.yaml')
    seen = json.loads((repo.tree / 'job.json').read_text())
    assert tuple(seen[k] for k in JOB_KEYS) == expected
    assert tuple(seen[f'default_{k}'] for k in JOB_KEYS) == tuple('unset' if v is None else v for v in expected)
    assert (seen['tmp'], seen['type']) == ('/mnt/user/Backup/ansibletemp/' if group == 'unraid' else '/backup', 'Servers')


def test_every_platform_job_is_only_in_group_vars(inventory):
    main = yaml.safe_load((ROOT / 'group_vars/all/00_main.yaml').read_text())
    hosts = {h: v['platform_jobs'] for h, v in inventory['_meta']['hostvars'].items() if 'platform_jobs' in v}
    assert set(hosts) == {*inventory['unraid']['hosts'], *inventory['docker_stacks']['hosts']}
    for jobs in hosts.values():
        for job, settings in jobs.items():
            assert not (ROOT / 'vars/configs/jobs' / f'{job}.yaml').exists(), job
            for key in settings:      # a setting without its line in 00_main.yaml would never be read
                assert main[key] == '{{ platform_job.%s }}' % key, (job, key)


def test_a_backup_of_several_platforms_makes_each_ones_own(repo, inventory):
    """Backup — Servers [Config] and Backup — Docker: one run over several platforms, whose backups keep their names."""
    registry = yaml.safe_load((ROOT / 'vars/configs/semaphore_templates.yaml').read_text())
    template = next(t for t in registry['semaphore_templates'] if t['name'] == 'Backup — Servers [Config] ▾')
    extra = next(e['json'] for e in registry['semaphore_environments'] if e['name'] == template['environment'])
    play = yaml.safe_load((ROOT / 'backup_hosts.yaml').read_text())[1]
    out = repo.tree / 'sets'
    out.mkdir()
    runs = {'all': extra, 'appdata': {'hosts_variable': 'docker_stacks:docker_run', 'backup_set': 'appdata'},
            'no set': {'hosts_variable': 'docker_run'}, 'pbs': {'hosts_variable': 'pbs'}}
    (repo.tree / 'sets.yaml').write_text(yaml.safe_dump([
        {'hosts': run['hosts_variable'], 'gather_facts': False, 'connection': 'local', 'vars': {**play['vars'], **run},
         'tasks': [{'ansible.builtin.copy': {'dest': '%s/%s-{{ inventory_hostname }}' % (out, name),
                                             'content': '{{ config_file }} {{ backup_name }} {{ _backup_stops_docker }}'}}]}
        for name, run in runs.items()], sort_keys=False))
    repo('ansible-playbook', 'sets.yaml')
    for host in inventory['unraid']['hosts']:
        assert (out / f'all-{host}').read_text() == 'unraid_os unRAID False'
        assert (out / f'appdata-{host}').read_text() == (out / f'no set-{host}').read_text() == 'docker_run Docker True'
    for host in inventory['docker_stacks']['hosts']:
        assert (out / f'appdata-{host}').read_text() == 'docker_stacks Docker False'
    for group, label in (('pve', 'PVE'), ('pve_standalone', 'Proxmox'), ('pbs', 'PBS')):
        for host in inventory[group]['hosts']:
            assert (out / f'all-{host}').read_text() == f'proxmox {label} False'
    assert (out / f"pbs-{inventory['pbs']['hosts'][0]}").read_text() == 'proxmox PBS False'


def test_docker_run_is_only_unraid(inventory):
    """backup_hosts.yaml handles the docker_run hosts under the kind unraid."""
    assert set(inventory['docker_run']['hosts']) == set(inventory['unraid']['hosts'])


def test_backup_hosts_knows_exactly_these_kinds():
    text = (ROOT / 'backup_hosts.yaml').read_text() + (ROOT / 'tasks/backup/host.yaml').read_text()
    used = set()
    for test in re.findall(r"backup_kind (?:==|!=|not in|in) (\[[^\]]*\]|'[a-z_]+')", text):
        used |= set(re.findall(r"'([a-z_]+)'", test))
    assert used == set(BACKUP_KINDS)


def test_own_entry_of_real_and_added_hosts(repo, inventory):
    """A host of the model has its own entry, over the empty defaults. A test VM added during the run has none until
    resolve_scope gives it a role; then it has the role's, also when the VM is in the model without stacks (amp here).
    The global lists, for questions about other hosts, agree."""
    amp = inventory['amp']['hosts'][0]
    added = {'dr-core': 'core', 'dr-apps': 'apps', 'dr-dev': 'dev', 'dr-vps': 'vps', 'dr-none': 'nothing', amp: 'core'}
    (repo.tree / 'play.yaml').write_text('''
- hosts: localhost
  gather_facts: false
  tasks:
    - ansible.builtin.add_host: {name: "{{ item }}", groups: docker_stacks, ansible_connection: local}
      loop: [dr-core, dr-apps, dr-dev, dr-vps, dr-none]
- hosts: docker_stacks:amp:localhost
  gather_facts: false
  vars:
    added: %s
    entry: {key: "{{ host_key }}", definition: "{{ host_definition }}", stacks: "{{ host_stacks }}", vip: "{{ host_vip }}"}
    listed: "{{ host_roles[inventory_hostname] | default('') }}"
  tasks:
    - ansible.builtin.set_fact: {before: "{{ entry }}"}
    - ansible.builtin.include_tasks: tasks/common/resolve_scope.yaml
      vars: {role: "{{ added[inventory_hostname] }}"}
      when: inventory_hostname in added
    - ansible.builtin.copy:
        dest: "{{ playbook_dir }}/out-{{ inventory_hostname }}.json"
        content: >-
          {{ {'before': before, 'after': entry, 'injected': _role_injected | default(false),
              'global': {'key': listed, 'definition': all_definitions[listed] | default({}),
                         'stacks': stack_assignments[inventory_hostname] | default([]),
                         'vip': vip_definitions[listed] | default({})}} | to_json }}
      delegate_to: localhost
      connection: local
''' % json.dumps(added))
    # Vault names the example file lacks: a definition must need nothing else, or no host could take its role.
    (repo.tree / 'made_up.json').write_text(json.dumps(gen_host_steps.made_up_vault(repo.tree)))
    repo('ansible-playbook', 'play.yaml', '-e', '@made_up.json')
    out = {p.name[4:-5]: json.loads(p.read_text()) for p in repo.tree.glob('out-*.json')}
    empty = {'key': '', 'definition': {}, 'stacks': [], 'vip': {}}
    core = next(h for h in inventory['core']['hosts'])
    assert out[core]['after']['key'] == 'core' and out[core]['after']['stacks'] and out[core]['after']['vip']
    assert out['localhost']['after'] == empty
    assert out['dr-none']['after'] == {**empty, 'key': 'nothing'}
    assert out[amp]['before']['key'] == 'amp' and out[amp]['after'] == out[core]['after']
    assert set(out) == {*inventory['docker_stacks']['hosts'], *added, 'localhost'}
    for host, seen in out.items():
        assert seen['injected'] is (host in added), host
        assert seen['after'] == seen['global'], host
        if host not in added:
            assert seen['before'] == seen['after'], host
        elif host != amp:
            assert seen['before'] == empty, host


def test_only_amp_has_a_software_version(inventory):
    hosts = {h for h, v in inventory['_meta']['hostvars'].items() if 'update_software_version_cmd' in v}
    assert hosts == set(inventory['amp']['hosts'])
    # the pattern has to survive YAML quoting: run its sed part on what ampinstmgr prints
    command = inventory['_meta']['hostvars'][hosts.pop()]['update_software_version_cmd'].split('|', 1)[1]
    out = subprocess.run(['sh', '-c', command], input='AMP Instance Manager v2.6.1.4 built today\n', text=True,
                         capture_output=True, check=True).stdout
    assert out == 'v2.6.1\n'

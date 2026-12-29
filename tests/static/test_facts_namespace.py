"""Facts are read as ansible_facts.<name>. ansible.cfg turns the second form (ansible_<name>) off, so a line that still
uses it finds nothing, and with a default() behind it nobody notices: every container would get the smallest memory
limit (group_vars/all/45_docker.yaml).
"""

import configparser
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# What `ansible -m setup` returns on Debian, Ubuntu, Proxmox and unRAID; names of one family by their start. Without
# ansible_local, which Ansible keeps as a variable in any case.
FACT = re.compile(
    r'\bansible_(?:(?:bios|board|chassis|default_ipv|distribution|effective|processor|product|real|selinux|system|swap|virtualization'
    r'|userspace)\w*|all_ipv[46]_addresses|apparmor|architecture|cmdline|date_time|device_links|devices|dns|domain|env|fips|flags'
    r'|form_factor|fqdn|hostname|interfaces|is_chroot|kernel(?:_version)?|loadavg|lsb|lvm|machine(?:_id)?'
    r'|mem(?:free|total|ory)_mb|mounts|nodename|os_family|pkg_mgr|proc_cmdline|python|python_version|service_mgr'
    r'|uptime_seconds|user_(?:dir|gecos|gid|id|shell|uid))\b(?!\s*=|/)')
SUFFIXES = {'.yaml', '.yml', '.j2', '.py', '.sh'}


def test_no_fact_as_a_variable_of_its_own():
    files = subprocess.run(['git', '-C', str(ROOT), 'ls-files'], capture_output=True, text=True, check=True).stdout
    hits = []
    for name in files.splitlines():
        path = ROOT / name
        if path.suffix in SUFFIXES and not name.startswith('tests/static/') and path.is_file():
            hits += ['%s:%d %s' % (name, n, m.group()) for n, line in enumerate(path.read_text(errors='ignore').splitlines(), 1)
                     for m in FACT.finditer(line)]
    assert not hits, 'write ansible_facts.<name>: ' + ', '.join(hits)


def test_the_setting_is_off():
    config = configparser.ConfigParser(interpolation=None)
    config.read(ROOT / 'ansible.cfg')
    assert config['defaults']['inject_facts_as_vars'] == 'False'

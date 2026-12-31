"""maintain_pve.yaml "Reconcile Proxmox HA", run for real in ansible-playbook on two nodes with a fake pvesh.

Pins: the cluster's settings are read and written once, not once per node; a run without ha_apply (and a check-mode run)
only reports; an apply writes what differs and reads it back; nothing leaves HA without ha_prune.
The shared logging and alert tasks are replaced by stubs that print what they were given.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]

# State in $PVE_STATE; every set, create and delete is also written to $PVE_STATE.log.
PVESH = '''#!%s
import json, os, sys
path = os.environ['PVE_STATE']
state = json.load(open(path))
verb, what, rest = sys.argv[1], sys.argv[2], sys.argv[3:]
if verb == 'get':
    print(json.dumps(state[what]))
    sys.exit()
with open(path + '.log', 'a') as f:
    f.write(' '.join(sys.argv[1:]) + '\\n')
opts = {rest[i][2:]: rest[i + 1] for i in range(0, len(rest), 2)}
entries = state['/cluster/ha/resources']
if what == '/cluster/options':
    for key, value in opts.items():
        state[what][key] = dict(kv.split('=') for kv in value.split(','))
elif verb == 'create':
    entries.append(opts)
else:
    entry = next(e for e in entries if e['sid'] == what.split('/')[-1])
    entries.remove(entry) if verb == 'delete' else entry.update(opts)
json.dump(state, open(path, 'w'))
''' % sys.executable

STUBS = {
    'tasks/common/probe_logging_db.yaml': 'stub',
    'tasks/common/resolve_semaphore_task.yaml': 'stub',
    'tasks/common/notify.yaml': "NOTIFY {{ discord_status }} {{ discord_detail }} {{ discord_fields | default('') }}",
    'tasks/common/log_mariadb.yaml': 'LOG {{ log_application }}/{{ log_subtype }} {{ log_hostname }} {{ log_status }}',
}


@pytest.fixture
def cluster(tmp_path):
    """core is stopped in HA, amp is missing, 999 should not be there; the options are right."""
    path = tmp_path / 'state.json'
    path.write_text(json.dumps({
        '/cluster/ha/resources': [{'sid': 'vm:400', 'state': 'stopped'}, {'sid': 'vm:999', 'state': 'started'}],
        '/cluster/options': {'ha': {'shutdown_policy': 'migrate'}, 'crs': {'ha': 'static'}, 'keyboard': 'en-us'},
        '/cluster/resources': [{'vmid': 400, 'name': 'core'}, {'vmid': 700, 'name': 'amp'}, {'vmid': 999, 'name': 'old'}],
    }))
    return path


def _run(tmp_path, state, *args):
    """Run the play; returns (output, the writes)."""
    plays = yaml.safe_load((ROOT / 'maintain_pve.yaml').read_text())
    play = next(p for p in plays if p['name'] == 'Reconcile Proxmox HA')
    play['become'] = False
    (tmp_path / 'play.yaml').write_text(yaml.safe_dump([play], sort_keys=False))
    for rel, text in STUBS.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump([{'name': 'Stub', 'ansible.builtin.debug': {'msg': text}}]))
    (tmp_path / 'tasks/pve').mkdir(exist_ok=True)
    for name in ('pve_ha.yaml', 'definitions_result.yaml'):
        (tmp_path / 'tasks/pve' / name).write_text((ROOT / 'tasks/pve' / name).read_text())
    (tmp_path / 'bin').mkdir(exist_ok=True)
    (tmp_path / 'bin/pvesh').write_text(PVESH)
    (tmp_path / 'bin/pvesh').chmod(0o755)
    (tmp_path / 'hosts.ini').write_text('[pve]\nnode1\nnode2\n')
    extra = {'ha_resources': [{'vmid': 400, 'name': 'core', 'state': 'started'}, {'vmid': 700, 'name': 'amp'}],
             'ha_options': {'shutdown_policy': 'migrate'}, 'ha_crs': {'ha': 'static'},
             'controller_fqdn': 'controller.lan', 'discord_color_success': 1, 'discord_color_warning': 2}
    switches = {'ha_apply': False, 'ha_prune': False}
    (tmp_path / 'group_vars').mkdir(exist_ok=True)
    (tmp_path / 'group_vars/all.yaml').write_text(yaml.safe_dump(dict(extra, **switches)))
    env = dict(os.environ, ANSIBLE_FILTER_PLUGINS=str(ROOT / 'filter_plugins'), ANSIBLE_NOCOLOR='1',
               PATH='%s:%s' % (tmp_path / 'bin', os.environ['PATH']), PVE_STATE=str(state))
    env.pop('ANSIBLE_CONFIG', None)
    env.pop('ANSIBLE_INVENTORY', None)
    exe = Path(sys.executable).with_name('ansible-playbook')
    cmd = [str(exe) if exe.exists() else 'ansible-playbook', '-i', 'hosts.ini', '-c', 'local', 'play.yaml',
           '-e', 'ansible_python_interpreter=%s' % sys.executable, *args]
    proc = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = Path(str(state) + '.log')
    return proc.stdout, log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize('args', [(), ('--check', '-e', 'ha_apply=yes')])
def test_without_an_apply_it_only_reports(tmp_path, cluster, args):
    out, writes = _run(tmp_path, cluster, *args)
    assert writes == []
    assert 'core (vm:400): state stopped (want state started)' in out
    assert 'amp (vm:700): not under HA' in out and 'old (vm:999): under HA' in out
    assert out.count('NOTIFY warning 3 difference(s)') == 1
    assert out.count('LOG Proxmox/HA controller.lan warning') == 1


def test_an_apply_writes_once_and_says_what(tmp_path, cluster):
    out, writes = _run(tmp_path, cluster, '-e', 'ha_apply=yes')
    assert writes == ['set /cluster/ha/resources/vm:400 --state started',
                      'create /cluster/ha/resources --sid vm:700 --state started']
    assert 'NOTIFY successful set core (vm:400) to state started; put amp (vm:700) under HA' in out
    assert 'NOTIFY warning 1 difference(s)' in out          # vm:999 stays until ha_prune


def test_in_sync_after_an_apply_with_prune(tmp_path, cluster):
    out, writes = _run(tmp_path, cluster, '-e', 'ha_apply=yes', '-e', 'ha_prune=yes')
    assert writes[-1] == 'delete /cluster/ha/resources/vm:999'
    assert 'NOTIFY warning' not in out and 'LOG Proxmox/HA controller.lan success' in out

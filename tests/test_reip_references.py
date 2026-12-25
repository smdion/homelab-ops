"""tasks/pve/reip_references.yaml: what else names a VMID when reip_vmid.yaml renames it (plan B10, LR-S12).

The real task file runs in ansible-playbook (check, then detach, then attach, as reip_vmid includes it) against a fake
Proxmox API that records every write.
"""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
OLD, NEW = 300, 400


@pytest.fixture
def pve():
    state = {
        'ha': [{'sid': 'vm:300', 'type': 'vm', 'state': 'stopped', 'max_restart': 1, 'max_relocate': 2,
                'comment': 'web', 'failback': 1, 'digest': 'abc'},
               {'sid': 'vm:301', 'type': 'vm', 'state': 'started'}],
        'rules': [], 'rules_status': 200,
        'replication': [{'id': '305-0', 'guest': 305, 'target': 'node2'}],
        'backup': [{'id': 'backup-a', 'vmid': '299,300,3001'}, {'id': 'backup-b', 'vmid': '3000'},
                   {'id': 'backup-c', 'pool': 'production'}, {'id': 'backup-d', 'vmid': 300}],
        'writes': [],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, data):
            body = json.dumps({'data': data}).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = unquote(urlparse(self.path).path).split('/api2/json/')[1]
            if path == 'cluster/ha/rules' and state['rules_status'] != 200:
                return self._send(state['rules_status'], None)
            table = {'cluster/ha/resources': 'ha', 'cluster/ha/rules': 'rules', 'cluster/replication': 'replication',
                     'cluster/backup': 'backup'}
            self._send(200, state[table[path]])

        def _write(self, method):
            path = unquote(urlparse(self.path).path).split('/api2/json/')[1]
            length = int(self.headers.get('Content-Length', 0) or 0)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()} if length else {}
            state['writes'].append((method, path, form))
            self._send(200, None)

        def do_POST(self):
            self._write('POST')

        def do_PUT(self):
            self._write('PUT')

        def do_DELETE(self):
            self._write('DELETE')

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state['port'] = server.server_address[1]
    yield state
    server.shutdown()


def _run(tmp_path, pve, phases=('check', 'detach', 'attach'), pool='production', check=False):
    base = 'http://127.0.0.1:%d/api2/json' % pve['port']
    tasks = [{'name': 'phase ' + p, 'ansible.builtin.include_tasks': str(ROOT / 'tasks/pve/reip_references.yaml'),
              'vars': {'_rr_phase': p}} for p in phases]
    tasks.append({'ansible.builtin.copy': {'content': '{{ _rr | to_json }}', 'dest': str(tmp_path / 'rr.json')},
                  'check_mode': False})
    play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
             'vars': {'ansible_python_interpreter': sys.executable, '_no_log': False, 'old_vmid': OLD,
                      'new_vmid': NEW, '_pve': {'base': base, 'auth': 'PVEAPIToken=x'},
                      '_vm_data': {'vmid': OLD, 'pool': pool} if pool else {'vmid': OLD}},
             'tasks': tasks}]
    (tmp_path / 'play.json').write_text(json.dumps(play))
    env = dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_LOCALHOST_WARNING='false')
    env.pop('ANSIBLE_CONFIG', None)
    cmd = ['ansible-playbook', '-i', 'localhost,', str(tmp_path / 'play.json')] + (['--check'] if check else [])
    res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=180)
    rr = json.loads((tmp_path / 'rr.json').read_text()) if (tmp_path / 'rr.json').exists() else None
    return res, rr


def test_moves_the_ha_resource_and_the_pool_member(tmp_path, pve):
    res, rr = _run(tmp_path, pve)
    assert res.returncode == 0, res.stdout + res.stderr
    assert rr['ha']['sid'] == 'vm:300' and rr['pool'] == 'production'
    assert rr['backup_jobs'] == ['backup-a', 'backup-d']  # by number only: not 3000/3001, not the pool job
    assert pve['writes'] == [
        ('DELETE', 'cluster/ha/resources/vm:300', {}),
        ('POST', 'cluster/ha/resources', {'sid': 'vm:400', 'state': 'stopped', 'max_restart': '1',
                                          'max_relocate': '2', 'comment': 'web', 'failback': '1'}),
        ('PUT', 'pools/production', {'vms': '400'}),
        ('PUT', 'pools/production', {'vms': '300', 'delete': '1'}),
    ]


def test_no_ha_and_no_pool_writes_nothing(tmp_path, pve):
    pve['ha'] = [{'sid': 'vm:301', 'type': 'vm', 'state': 'started'}]
    res, rr = _run(tmp_path, pve, pool='')
    assert res.returncode == 0, res.stdout + res.stderr
    assert rr['ha'] == {} and pve['writes'] == []


@pytest.mark.parametrize('blocker', ['replication', 'rule'])
def test_refuses_a_replication_job_or_an_ha_rule_before_any_write(tmp_path, pve, blocker):
    if blocker == 'replication':
        pve['replication'].append({'id': '300-0', 'guest': 300, 'target': 'node2'})
    else:
        pve['rules'] = [{'rule': 'keep-apart', 'type': 'resource-affinity', 'resources': 'vm:299, vm:300'}]
    res, _ = _run(tmp_path, pve)
    assert res.returncode != 0
    assert 'can\'t be renamed' in res.stdout
    assert pve['writes'] == []


def test_pve8_without_a_rules_api_is_not_a_blocker(tmp_path, pve):
    pve['rules_status'] = 501
    res, _ = _run(tmp_path, pve, phases=('check',))
    assert res.returncode == 0, res.stdout + res.stderr


def test_check_mode_reads_and_writes_nothing(tmp_path, pve):
    res, rr = _run(tmp_path, pve, check=True)
    assert res.returncode == 0, res.stdout + res.stderr
    assert rr['ha']['sid'] == 'vm:300'
    assert pve['writes'] == []


def test_reip_vmid_wires_the_phases_around_the_rename():
    import yaml
    tasks = yaml.safe_load((ROOT / 'reip_vmid.yaml').read_text())[0]['tasks']
    order = []
    for t in tasks:
        for inner in t.get('block', [t]):
            if 'reip_references.yaml' in str(inner.get('ansible.builtin.include_tasks', '')):
                order.append(inner['vars']['_rr_phase'])
            elif inner.get('name', '').startswith(('Rename LVM', 'Rename RBD', 'Rename config', 'Move the guest firewall')):
                order.append(inner['name'].split(' —')[0])
    assert order == ['check', 'detach', 'Rename LVM volumes', 'Rename RBD images', 'Rename config file',
                     'Move the guest firewall file', 'attach']

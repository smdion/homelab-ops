"""maintain_pve.yaml "Manage PVE resource pools", run for real in ansible-playbook against a fake PVE API.

Pins the API calls: a missing pool is created with its comment, only VMs that are not members yet are added (with
allow-move), a run with nothing to do writes nothing, and a check-mode run reads everything and writes nothing.
The shared logging and alert tasks are replaced by stubs.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]

NET = {100: 'virtio=x,bridge=vmbr0', 105: 'virtio=x,bridge=vmbr0', 800: 'virtio=x,bridge=vmbr0',
       810: 'virtio=x,bridge=vmbr0,tag=1682', 910: 'virtio=x,bridge=vmbr0,tag=1683', 911: 'virtio=x,tag=1683'}
VMS = [{'vmid': v, 'name': 'vm%d' % v, 'node': 'pve1', 'type': 'qemu', 'template': 0} for v in NET] + [
    {'vmid': 128, 'name': 'tmpl', 'node': 'pve1', 'type': 'qemu', 'template': 1},
    {'vmid': 200, 'name': 'ct', 'node': 'pve1', 'type': 'lxc', 'template': 0},
    {'vmid': 300, 'node': 'pve9', 'type': 'qemu', 'status': 'unknown'}]      # what PVE says of a guest of a node that is off
IN_SYNC = {'production': [100], 'hosted': [800], 'public_hosted': [810], 'test': [910, 911]}


@pytest.fixture
def api():
    """A PVE API with ``server.pools`` as its state; ``server.writes`` records every POST and PUT."""
    class Handler(BaseHTTPRequestHandler):
        def _answer(self, code, data=None):
            body = json.dumps({'data': data}).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split('?')[0].removeprefix('/api2/json')
            pools = self.server.pools
            if path == '/cluster/resources':
                return self._answer(200, VMS)
            if path == '/pools':
                return self._answer(200, [{'poolid': p} for p in pools])
            if path.startswith('/pools/'):
                name = path.split('/')[-1]
                if name not in pools:
                    return self._answer(500)          # as PVE answers for a pool that does not exist
                return self._answer(200, {'members': [{'type': 'qemu', 'vmid': v} for v in pools[name]]})
            vmid = int(path.split('/')[-2])
            return self._answer(200, {'net0': NET[vmid]})

        def _write(self):
            form = parse_qs(self.rfile.read(int(self.headers.get('Content-Length', 0))).decode())
            form = {k: v[0] for k, v in form.items()}
            self.server.writes.append((self.command, self.path.removeprefix('/api2/json'), form))
            if self.command == 'POST':
                self.server.pools[form['poolid']] = []
            self._answer(200)

        do_POST = do_PUT = _write

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.writes = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


def _sync(tmp_path, server, *args):
    plays = yaml.safe_load((ROOT / 'maintain_pve.yaml').read_text())
    play = next(p for p in plays if p['name'] == 'Manage PVE resource pools')
    (tmp_path / 'play.yaml').write_text(yaml.safe_dump([play], sort_keys=False, allow_unicode=True))
    for rel in ('tasks/common/probe_logging_db.yaml', 'tasks/common/resolve_semaphore_task.yaml'):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('- name: Stub\n  ansible.builtin.debug:\n    msg: stub\n')
    (tmp_path / 'tasks/common/maintenance_finish.yaml').write_text(
        '- name: Stub finish\n  ansible.builtin.assert:\n    that: not maintenance_failed\n')
    (tmp_path / 'tasks/pve').mkdir()
    for name in ('pve_api_call.yaml', 'pve_pool_sync.yaml'):
        shutil.copy(ROOT / 'tasks/pve' / name, tmp_path / 'tasks/pve')
    extra = {'pve_api_base': 'http://127.0.0.1:%d/api2/json' % server.server_port, 'pve_api_auth': 'PVEAPIToken=test',
             'controller_fqdn': 'controller.lan', '_no_log': False, 'pve_pool_exclude_vmids': [105],
             'pve_pool_production': 'production', 'pve_pool_hosted': 'hosted', 'pve_pool_hosted_vmid_min': 800,
             'pve_pool_hosted_vmid_max': 899, 'pve_pool_public_hosted': 'public_hosted',
             'pve_pool_public_hosted_vlan': 1682, 'pve_pool_test': 'test', 'pve_pool_test_vlan': 1683}
    env = dict(os.environ, ANSIBLE_FILTER_PLUGINS=str(ROOT / 'filter_plugins'), ANSIBLE_NOCOLOR='1',
               ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false')
    env.pop('ANSIBLE_CONFIG', None)
    cmd = [str(Path(sys.executable).with_name('ansible-playbook')), '-i', 'localhost,', '-c', 'local',
           'play.yaml', '-e', json.dumps(extra), *args]
    if not Path(cmd[0]).exists():
        cmd[0] = 'ansible-playbook'
    proc = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


def test_creates_the_missing_pool_and_adds_only_new_members(tmp_path, api):
    api.pools = {'production': [], 'hosted': [800], 'public_hosted': [810]}
    out = _sync(tmp_path, api)
    assert api.writes == [
        ('POST', '/pools', {'poolid': 'test',
                            'comment': 'Ephemeral test VMs (VLAN 1683) — excluded from PBS backup jobs'}),
        ('PUT', '/pools/production', {'vms': '100', 'allow-move': '1'}),
        ('PUT', '/pools/test', {'vms': '910,911', 'allow-move': '1'})]
    assert 'test (2 VMs, 2 new): 910, 911' in out and 'hosted (1 VMs, 0 new): 800' in out


def test_nothing_to_do_writes_nothing(tmp_path, api):
    api.pools = {k: list(v) for k, v in IN_SYNC.items()}
    _sync(tmp_path, api)
    assert api.writes == []


def test_check_mode_reads_and_reports_but_writes_nothing(tmp_path, api):
    api.pools = {'production': [], 'hosted': [800], 'public_hosted': [810]}
    out = _sync(tmp_path, api, '--check')
    assert api.writes == []
    assert 'production (1 VMs, 1 new): 100' in out and 'test (2 VMs, 2 new): 910, 911' in out

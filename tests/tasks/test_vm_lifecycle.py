"""VM lifecycle guards: tasks/vm/destroy_vm.yaml, tasks/vm/assert_guest_identity.yaml, tasks/pve/wait_task.yaml and
tasks/vm/advance_test_slot.yaml, run with ansible-playbook against a local stub of the Proxmox API.

The stub is an HTTPS server on 127.0.0.1 (self-signed certificate, made per test session) that answers the few
endpoints these task files and community.proxmox.proxmox_kvm use, keeps a small guest table and records every
request, so a test can show what was written and what was not. Nothing talks to a real Proxmox host.

The task files run unchanged: the test playbook sits in a temp directory next to a `tasks` symlink to this repo's
tasks/, so their `tasks/<area>/<name>.yaml` includes resolve as in a real run.
"""

import datetime
import ipaddress
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest

ROOT = Path(__file__).resolve().parents[2]
NODE = 'pve1'


def _tool(name):
    local = Path(sys.executable).parent / name
    return str(local) if local.exists() else shutil.which(name)


def _upid(kind, vmid):
    return 'UPID:%s:0000ABCD:0000EF01:65000000:%s:%s:root@pam!ci:' % (NODE, kind, vmid)


@pytest.fixture(scope='session')
def tls_files(tmp_path_factory):
    """A throwaway self-signed certificate for 127.0.0.1 (cryptography ships with ansible-core)."""
    x509 = pytest.importorskip('cryptography.x509')
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, '127.0.0.1')])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),
                           critical=False)
            .sign(key, hashes.SHA256()))
    d = tmp_path_factory.mktemp('tls')
    (d / 'cert.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (d / 'key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()))
    return str(d / 'cert.pem'), str(d / 'key.pem')


class PveStub:
    """Answers the Proxmox API calls of the destroy / wait / identity tasks from an in-memory guest table.

    guests          vmid -> {vmid, name, type, node, status}
    delete_keeps    the guest delete task ends OK but the guest stays (what a silent no-op looks like afterwards)
    shutdown_error  the shutdown POST answers HTTP 500 with this message (e.g. a VM locked by a backup)
    task_exit       {upid: exitstatus} for tasks this stub did not start itself (wait_task tests); None = never stops
    backups         {storage: [volid]}, each volid naming its VMID as PBS does (backup/vm/900/...)
    snapshots       the names of the snapshots a VM has; snapshot_exit {qmsnapshot|qmrollback|qmdelsnapshot: exitstatus}
    """

    def __init__(self, tls, guests=(), delete_keeps=False, shutdown_error=None, task_exit=None, backups=None,
                 snapshots=('current',), snapshot_exit=None):
        self.snapshots, self.snapshot_exit = snapshots, snapshot_exit or {}
        self.backups = {s: list(v) for s, v in (backups or {}).items()}
        self.guests = {g['vmid']: dict(g) for g in guests}
        self.delete_keeps = delete_keeps
        self.shutdown_error = shutdown_error
        self.tasks = dict(task_exit or {})
        self.requests = []
        self.unknown = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status, data, message=None):
                body = json.dumps({'data': data} if message is None else {'data': data, 'message': message}).encode()
                # PVE puts the error in the HTTP reason phrase too (proxmoxer reports it from there)
                self.send_response(status, message)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _route(self, method):
                url = urlparse(self.path)
                path = unquote(url.path)
                query = parse_qs(url.query)
                length = int(self.headers.get('Content-Length', 0) or 0)
                if length:
                    self.rfile.read(length)
                stub.requests.append((method, path))
                parts = path.split('/')[3:]          # after /api2/json/
                if method == 'GET' and parts == ['version']:
                    return self._send(200, {'version': '8.4.1', 'release': '8.4', 'repoid': 'stub'})
                if method == 'GET' and parts == ['cluster', 'resources']:
                    assert query.get('type') == ['vm'], query
                    return self._send(200, [dict(g, id='%s/%s' % (g['type'], g['vmid']))
                                            for g in stub.guests.values()])
                if method == 'GET' and parts == ['cluster', 'ha', 'resources']:
                    return self._send(200, [])
                if len(parts) >= 4 and parts[0] == 'nodes' and parts[2] == 'tasks':
                    upid = parts[3]
                    if parts[4:] == ['log']:
                        return self._send(200, [{'n': 1, 't': 'stub log'},
                                                {'n': 2, 't': 'WARN: stub warning one'},
                                                {'n': 3, 't': 'TASK WARNINGS: 1'}])
                    if upid not in stub.tasks:
                        return self._send(500, None, 'no such task')
                    exitstatus = stub.tasks[upid]
                    if exitstatus is None:
                        return self._send(200, {'upid': upid, 'status': 'running'})
                    return self._send(200, {'upid': upid, 'status': 'stopped', 'exitstatus': exitstatus})
                if len(parts) >= 4 and parts[0] == 'nodes' and parts[2] == 'qemu':
                    vmid = int(parts[3])
                    guest = stub.guests.get(vmid)
                    if guest is None:
                        return self._send(500, None, 'Configuration file does not exist')
                    if method == 'GET' and parts[4:] == ['status', 'current']:
                        return self._send(200, {'status': guest['status'], 'vmid': vmid})
                    if method == 'POST' and parts[4:] == ['status', 'shutdown']:
                        if stub.shutdown_error:
                            return self._send(500, None, stub.shutdown_error)
                        guest['status'] = 'stopped'
                        stub.tasks[_upid('qmshutdown', vmid)] = 'OK'
                        return self._send(200, _upid('qmshutdown', vmid))
                    if method == 'DELETE' and parts[4:] == []:
                        if guest['status'] == 'running':
                            return self._send(500, None, 'VM %d is running - destroy failed' % vmid)
                        if not stub.delete_keeps:
                            del stub.guests[vmid]
                        stub.tasks[_upid('qmdestroy', vmid)] = 'OK'
                        return self._send(200, _upid('qmdestroy', vmid))
                    if parts[4:5] == ['snapshot']:
                        if method == 'GET':
                            return self._send(200, [{'name': s} for s in stub.snapshots])
                        kind = 'qmdelsnapshot' if method == 'DELETE' else 'qmrollback' if parts[-1] == 'rollback' else 'qmsnapshot'
                        stub.tasks[_upid(kind, vmid)] = stub.snapshot_exit.get(kind, 'OK')
                        return self._send(200, _upid(kind, vmid))
                if len(parts) >= 5 and parts[2] == 'storage' and parts[4] == 'content':
                    held = stub.backups[parts[3]]
                    if method == 'GET':
                        return self._send(200, [{'volid': v, 'ctime': 1} for v in held if '/%s/' % query['vmid'][0] in v])
                    held.remove('/'.join(parts[5:]))
                    return self._send(200, None)
                if len(parts) >= 4 and parts[2] == 'lxc':
                    guest = stub.guests[int(parts[3])]
                    if method == 'PUT' and parts[4:] == ['config']:
                        guest['protection'] = 0
                        return self._send(200, None)
                    if method == 'POST' and parts[4:] == ['status', 'stop']:
                        guest['status'] = 'stopped'
                        stub.tasks[_upid('vzstop', guest['vmid'])] = 'OK'
                        return self._send(200, _upid('vzstop', guest['vmid']))
                    if method == 'DELETE' and parts[4:] == []:
                        if guest['status'] == 'running' or guest.get('protection'):
                            return self._send(500, None, 'CT is running or protected')
                        assert query == {'purge': ['1'], 'destroy-unreferenced-disks': ['1']}, query
                        del stub.guests[guest['vmid']]
                        stub.tasks[_upid('vzdestroy', guest['vmid'])] = 'OK'
                        return self._send(200, _upid('vzdestroy', guest['vmid']))
                stub.unknown.append((method, path))
                return self._send(501, None, 'stub: not implemented')

            def do_GET(self):
                self._route('GET')

            def do_POST(self):
                self._route('POST')

            def do_PUT(self):
                self._route('PUT')

            def do_DELETE(self):
                self._route('DELETE')

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*tls)
        self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def writes(self):
        return [r for r in self.requests if r[0] != 'GET']

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def stub_factory(tls_files):
    made = []

    def make(**kwargs):
        stub = PveStub(tls_files, **kwargs)
        made.append(stub)
        return stub

    yield make
    for stub in made:
        stub.close()


def run_tasks(tmp_path, tasks, port=1, extra_vars=None):
    """Run `tasks` (a list of task dicts) in a localhost play wired to the stub on `port`; return (rc, output)."""
    playbook_bin = _tool('ansible-playbook')
    if not playbook_bin:
        pytest.skip('ansible-playbook not installed')
    (tmp_path / 'tasks').symlink_to(ROOT / 'tasks')
    play_vars = {
        'ansible_python_interpreter': sys.executable,
        '_no_log': False,
        'pve_api_port': port,
        '_pve': {
            'api_host': '127.0.0.1', 'api_user': 'root@pam', 'api_token_id': 'ci', 'api_token_secret': 'secret',
            'base': 'https://127.0.0.1:%d/api2/json' % port, 'auth': 'PVEAPIToken=root@pam!ci=secret',
        },
    }
    play_vars.update(extra_vars or {})
    playbook = tmp_path / 'play.yaml'
    playbook.write_text(json.dumps([{
        'name': 'vm lifecycle test', 'hosts': 'localhost', 'connection': 'local', 'gather_facts': False,
        'vars': play_vars, 'tasks': tasks,
    }]))
    env = dict(os.environ, ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
               ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false', ANSIBLE_DEPRECATION_WARNINGS='false')
    env.pop('ANSIBLE_CONFIG', None)
    proc = subprocess.run([playbook_bin, '-i', 'localhost,', str(playbook)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=300, check=False)
    return proc.returncode, proc.stdout + proc.stderr


def _has_proxmox_collection():
    galaxy = _tool('ansible-galaxy')
    if not galaxy:
        return False
    out = subprocess.run([galaxy, 'collection', 'list', 'community.proxmox'], capture_output=True, text=True,
                         check=False).stdout
    return 'community.proxmox' in out


needs_proxmox = pytest.mark.skipif(not _has_proxmox_collection(), reason='community.proxmox not installed')


def _guest(vmid, name, status='running', gtype='qemu'):
    return {'vmid': vmid, 'name': name, 'type': gtype, 'node': NODE, 'status': status}


def destroy(tmp_path, stub, vmid=1301, name='test-vm1', **extra):
    tasks = [
        {'name': 'Destroy', 'ansible.builtin.include_tasks': 'tasks/vm/destroy_vm.yaml',
         'vars': dict({'_destroy_vmid': vmid, '_destroy_node': NODE, '_destroy_name': name}, **extra)},
        {'name': 'Marker', 'ansible.builtin.debug': {'msg': 'DESTROY_DONE gone={{ _destroy_gone }}'}},
    ]
    return run_tasks(tmp_path, tasks, port=stub.port)


# ── destroy_vm ────────────────────────────────────────────────────────────────


@needs_proxmox
def test_destroy_stops_deletes_and_confirms(tmp_path, stub_factory):
    stub = stub_factory(guests=[_guest(1301, 'test-vm1')])
    rc, out = destroy(tmp_path, stub)
    assert rc == 0, out
    assert 'DESTROY_DONE gone=True' in out, out
    assert ('POST', '/api2/json/nodes/pve1/qemu/1301/status/shutdown') in stub.writes(), stub.requests
    assert ('DELETE', '/api2/json/nodes/pve1/qemu/1301') in stub.writes(), stub.requests
    assert 1301 not in stub.guests
    assert not stub.unknown, stub.unknown


@needs_proxmox
def test_module_without_force_reports_success_and_deletes_nothing(tmp_path, stub_factory):
    """The trap the fix closes: proxmox_kvm state=absent without force on a running VM is a 'success' (rc 0)."""
    stub = stub_factory(guests=[_guest(1301, 'test-vm1')])
    rc, out = run_tasks(tmp_path, [{'name': 'Old-style delete', 'community.proxmox.proxmox_kvm': {
        'api_host': '127.0.0.1', 'api_port': stub.port, 'api_user': 'root@pam', 'api_token_id': 'ci',
        'api_token_secret': 'secret', 'validate_certs': False, 'node': NODE, 'vmid': 1301, 'state': 'absent',
        'purge': True}, 'register': 'r'},
        {'name': 'Show', 'ansible.builtin.debug': {'msg': 'OLD changed={{ r.changed }} msg={{ r.msg }}'}}],
        port=stub.port)
    assert rc == 0, out
    assert 'OLD changed=False msg=VM 1301 is running. Stop it before deletion or use force=true.' in out, out
    assert stub.writes() == [], stub.requests
    assert 1301 in stub.guests


@needs_proxmox
def test_destroy_fails_when_vm_is_still_present_after_delete(tmp_path, stub_factory):
    stub = stub_factory(guests=[_guest(1301, 'test-vm1')], delete_keeps=True)
    rc, out = destroy(tmp_path, stub)
    assert rc != 0, out
    assert 'still present after the delete' in out, out
    assert 'DESTROY_DONE' not in out, out


@needs_proxmox
def test_destroy_stop_failure_fails_before_the_delete(tmp_path, stub_factory):
    stub = stub_factory(guests=[_guest(1301, 'test-vm1')], shutdown_error="VM is locked (backup)")
    rc, out = destroy(tmp_path, stub)
    assert rc != 0, out
    assert 'locked (backup)' in out, out
    assert not [r for r in stub.requests if r[0] == 'DELETE'], stub.requests
    assert 'DESTROY_DONE' not in out, out


@needs_proxmox
@pytest.mark.parametrize('live', [_guest(1301, 'someone-else'), _guest(1301, 'test-vm1', gtype='lxc')],
                         ids=['other-name', 'ct-at-vmid'])
def test_destroy_identity_mismatch_writes_nothing(tmp_path, stub_factory, live):
    stub = stub_factory(guests=[live])
    rc, out = destroy(tmp_path, stub)
    assert rc != 0, out
    assert 'not the QEMU VM' in out and 'Nothing was changed' in out, out
    assert stub.writes() == [], stub.requests
    assert 1301 in stub.guests


@needs_proxmox
def test_destroy_expect_name_override(tmp_path, stub_factory):
    """retire_vm passes expect_live_name as _destroy_expect_name: a guest renamed on purpose is accepted."""
    stub = stub_factory(guests=[_guest(1301, 'renamed-on-purpose', status='stopped')])
    rc, out = destroy(tmp_path, stub, _destroy_expect_name='renamed-on-purpose')
    assert rc == 0, out
    assert 'DESTROY_DONE gone=True' in out, out


@needs_proxmox
def test_destroy_of_a_free_vmid_is_a_noop(tmp_path, stub_factory):
    stub = stub_factory(guests=[_guest(1302, 'test-vm2')])
    rc, out = destroy(tmp_path, stub)
    assert rc == 0, out
    assert 'DESTROY_DONE gone=True' in out, out
    assert stub.writes() == [], stub.requests


# ── destroy_ct and guest_backups (retire_vm.yaml) ─────────────────────────────


def destroy_ct(tmp_path, stub, live):
    task = {'name': 'Destroy', 'ansible.builtin.include_tasks': 'tasks/pve/destroy_ct.yaml',
            'vars': {'_dc_live': live, '_dc_expect': 'syslog', '_dc_base': '{{ _pve.base }}', '_dc_auth': '{{ _pve.auth }}'}}
    return run_tasks(tmp_path, [task], port=stub.port)


@pytest.mark.parametrize('status', ['running', 'stopped'])
def test_a_protected_ct_is_stopped_and_deleted(tmp_path, stub_factory, status):
    live = dict(_guest(950, 'syslog', status=status, gtype='lxc'), protection=1)
    stub = stub_factory(guests=[live])
    rc, out = destroy_ct(tmp_path, stub, live)
    assert rc == 0, out
    assert stub.guests == {}, stub.requests
    assert [r[0] for r in stub.writes()] == (['PUT', 'POST', 'DELETE'] if status == 'running' else ['PUT', 'DELETE'])


@pytest.mark.parametrize('live', [_guest(950, 'other', gtype='lxc'), _guest(950, 'syslog')], ids=['other-name', 'vm-at-vmid'])
def test_another_guest_at_the_vmid_of_a_ct_is_left_alone(tmp_path, stub_factory, live):
    stub = stub_factory(guests=[live])
    rc, out = destroy_ct(tmp_path, stub, live)
    assert rc != 0 and 'Nothing was changed: VMID 950 is' in out, out
    assert stub.writes() == [], stub.requests


def test_only_the_backups_of_the_guest_are_listed_and_deleted(tmp_path, stub_factory):
    stub = stub_factory(backups={'pbs': ['pbs:backup/vm/900/2026-12-29T07:00:00Z', 'pbs:backup/vm/901/2026-12-29T07:00:00Z'],
                                 'pbs2': ['pbs2:backup/vm/900/2026-12-28T07:00:00Z']})
    common = {'_gb_base': '{{ _pve.base }}', '_gb_auth': '{{ _pve.auth }}', '_gb_node': NODE}
    include = {'ansible.builtin.include_tasks': 'tasks/pve/guest_backups.yaml'}
    rc, out = run_tasks(tmp_path, [
        dict(include, name='List', vars=dict(common, _gb_action='list', _gb_vmid=900, _gb_storages=['pbs', 'pbs2'])),
        {'name': 'Marker', 'ansible.builtin.debug': {'msg': 'FOUND {{ _gb_list | length }} on {{ _gb_list | map(attribute="storage") | join(",") }}'}},
        dict(include, name='Delete', vars=dict(common, _gb_action='delete')),
    ], port=stub.port)
    assert rc == 0, out
    assert 'FOUND 2 on pbs,pbs2' in out, out
    assert stub.backups == {'pbs': ['pbs:backup/vm/901/2026-12-29T07:00:00Z'], 'pbs2': []}


# ── assert_guest_identity (no HTTP when the caller hands over the resources) ──


@pytest.mark.parametrize('resources,ok,mismatch', [
    ([_guest(400, 'core')], True, False),
    ([_guest(401, 'apps')], True, False),                       # VMID free
    ([_guest(400, 'other')], False, True),
    ([_guest(400, 'core', gtype='lxc')], False, True),
], ids=['match', 'free', 'other-name', 'ct'])
def test_assert_guest_identity(tmp_path, resources, ok, mismatch):
    rc, out = run_tasks(tmp_path, [
        {'name': 'Identity', 'block': [
            {'name': 'Check', 'ansible.builtin.include_tasks': 'tasks/vm/assert_guest_identity.yaml',
             'vars': {'_gi_vmid': 400, '_gi_expect_name': 'core', '_gi_resources': resources}},
            {'name': 'Passed', 'ansible.builtin.debug': {'msg': 'IDENTITY_OK'}},
        ], 'rescue': [
            {'name': 'Failed', 'ansible.builtin.debug': {'msg': 'IDENTITY_FAILED mismatch={{ _gi_mismatch }}'}},
        ]},
    ])
    assert rc == 0, out
    if ok:
        assert 'IDENTITY_OK' in out, out
    else:
        assert 'IDENTITY_FAILED mismatch=%s' % mismatch in out, out


def test_assert_guest_identity_reads_the_cluster_when_not_given(tmp_path, stub_factory):
    stub = stub_factory(guests=[_guest(400, 'not-core')])
    rc, out = run_tasks(tmp_path, [
        {'name': 'Check', 'ansible.builtin.include_tasks': 'tasks/vm/assert_guest_identity.yaml',
         'vars': {'_gi_vmid': 400, '_gi_expect_name': 'core'}},
    ], port=stub.port)
    assert rc != 0, out
    assert "'not-core'" in out, out
    assert stub.requests == [('GET', '/api2/json/cluster/resources')], stub.requests


# ── The snapshot of a restore test (test_snapshot_take, test_snapshot_revert) ─────────────────────────────────

SNAPSHOT = '/api2/json/nodes/pve1/qemu/1301/snapshot'


def snapshot(tmp_path, stub, half):
    return run_tasks(tmp_path, [
        {'name': 'Half', 'ansible.builtin.include_tasks': 'tasks/vm/test_snapshot_%s.yaml' % half},
        {'name': 'Marker', 'ansible.builtin.debug': {'msg': 'HALF_DONE'}},
    ], port=stub.port, extra_vars={'_vm': {'vm_id': 1301, 'vm_name': 'test-vm1'}, '_vm_actual_node': NODE})


@pytest.mark.parametrize('there, writes', [
    (['current'], [('POST', SNAPSHOT)]),
    (['current', 'pre-test-restore'], [('DELETE', SNAPSHOT + '/pre-test-restore'), ('POST', SNAPSHOT)]),
])
def test_the_snapshot_is_taken_after_an_old_one_is_gone(tmp_path, stub_factory, there, writes):
    stub = stub_factory(guests=[_guest(1301, 'test-vm1')], snapshots=there)
    rc, out = snapshot(tmp_path, stub, 'take')
    assert rc == 0 and 'HALF_DONE' in out, out
    assert stub.writes() == writes, stub.requests


def test_a_snapshot_that_fails_stops_the_restore_test(tmp_path, stub_factory):
    stub = stub_factory(guests=[_guest(1301, 'test-vm1')], snapshot_exit={'qmsnapshot': 'no space left'})
    rc, out = snapshot(tmp_path, stub, 'take')
    assert rc != 0 and 'ended with exitstatus no space left' in out and 'HALF_DONE' not in out, out


@needs_proxmox
@pytest.mark.parametrize('exitstatus', ['OK', 'rollback failed'])
def test_the_snapshot_is_only_deleted_after_a_good_rollback(tmp_path, stub_factory, exitstatus):
    stub = stub_factory(guests=[_guest(1301, 'test-vm1')], snapshot_exit={'qmrollback': exitstatus})
    rc, out = snapshot(tmp_path, stub, 'revert')
    assert (rc == 0) == (exitstatus == 'OK') == ('HALF_DONE' in out), out
    deleted = ('DELETE', SNAPSHOT + '/pre-test-restore') in stub.writes()
    assert deleted == (exitstatus == 'OK'), stub.requests


# ── wait_task ────────────────────────────────────────────────────────────────


def wait(tmp_path, stub, upid, **extra):
    return run_tasks(tmp_path, [
        {'name': 'Wait', 'ansible.builtin.include_tasks': 'tasks/pve/wait_task.yaml',
         'vars': dict({'_wt_upid': upid, '_wt_label': 'stub task', '_wt_delay': 1}, **extra)},
        {'name': 'Marker', 'ansible.builtin.debug': {'msg': 'WAIT_DONE'}},
    ], port=stub.port)


def test_wait_task_ok(tmp_path, stub_factory):
    upid = _upid('qmrollback', 1301)
    stub = stub_factory(task_exit={upid: 'OK'})
    rc, out = wait(tmp_path, stub, upid)
    assert rc == 0, out
    assert 'WAIT_DONE' in out, out
    assert ('GET', '/api2/json/nodes/pve1/tasks/%s/status' % upid) in stub.requests, stub.requests


def test_wait_task_passes_with_warnings_and_shows_them(tmp_path, stub_factory):
    """Owner decision (PR #161): "WARNINGS: <n>" passes, as in proxmox_kvm, and the warnings are shown."""
    upid = _upid('qmsnapshot', 1301)
    stub = stub_factory(task_exit={upid: 'WARNINGS: 1'})
    rc, out = run_tasks(tmp_path, [
        {'name': 'Wait', 'ansible.builtin.include_tasks': 'tasks/pve/wait_task.yaml',
         'vars': {'_wt_upid': upid, '_wt_label': 'stub task', '_wt_delay': 1}},
        {'name': 'Marker', 'ansible.builtin.debug': {
            'msg': 'WAIT_DONE count={{ _wt_warnings.count }} lines={{ _wt_warnings.lines | join(",") }}'}},
    ], port=stub.port)
    assert rc == 0, out
    assert 'finished with 1 warning(s): WARN: stub warning one' in out, out
    assert 'WAIT_DONE count=1 lines=WARN: stub warning one' in out, out
    assert ('GET', '/api2/json/nodes/pve1/tasks/%s/log' % upid) in stub.requests, stub.requests


@pytest.mark.parametrize('exitstatus', ['WARNINGS: some', 'WARN', 'interrupted by signal'])
def test_wait_task_fails_on_other_exitstatus(tmp_path, stub_factory, exitstatus):
    upid = _upid('qmrollback', 1301)
    stub = stub_factory(task_exit={upid: exitstatus})
    rc, out = wait(tmp_path, stub, upid)
    assert rc != 0, out
    assert 'ended with exitstatus %s, not OK' % exitstatus in out, out
    assert 'WAIT_DONE' not in out, out


def test_wait_task_fails_on_bad_exitstatus(tmp_path, stub_factory):
    upid = _upid('qmrollback', 1301)
    stub = stub_factory(task_exit={upid: "snapshot 'pre-test-restore' does not exist"})
    rc, out = wait(tmp_path, stub, upid)
    assert rc != 0, out
    assert "ended with exitstatus snapshot 'pre-test-restore' does not exist, not OK" in out, out
    assert 'WAIT_DONE' not in out, out


def test_wait_task_times_out(tmp_path, stub_factory):
    upid = _upid('qmsnapshot', 1301)
    stub = stub_factory(task_exit={upid: None})
    rc, out = wait(tmp_path, stub, upid, _wt_timeout=3)
    assert rc != 0, out
    assert 'did not finish within 3s (last status: running)' in out, out
    assert 'WAIT_DONE' not in out, out
    polls = len([r for r in stub.requests if '/tasks/' in r[1]])
    assert 3 <= polls <= 4, stub.requests      # timeout 3 s / delay 1 s: the first poll plus the retries


# ── advance_test_slot: every per-slot field follows the new index, the MAC included ──


def test_auto_advance_moves_the_mac_with_the_index(tmp_path):
    definitions = ROOT / 'vars' / 'definitions' / 'generated' / 'vm_definitions.yaml'
    running = [{'vmid': v, 'name': 'test-vm%d' % (v - 1300), 'type': 'qemu', 'node': NODE, 'status': 'running'}
               for v in (1300, 1301, 1302)]
    rc, out = run_tasks(tmp_path, [
        {'name': 'Load the real definitions', 'ansible.builtin.include_vars': {'file': str(definitions)}},
        {'name': 'Slot 0 as build_ubuntu resolves it', 'ansible.builtin.set_fact': {
            '_vm': "{{ vm_definitions['test-vm'] }}",
            '_cluster_vms': {'json': {'data': running}}}},
        {'name': 'Before', 'ansible.builtin.assert': {'that': ["_vm.vm_mac == '02:00:00:00:13:00'"]}},
        {'name': 'Advance', 'ansible.builtin.include_tasks': 'tasks/vm/advance_test_slot.yaml'},
        {'name': 'After', 'ansible.builtin.debug': {
            'msg': 'SLOT id={{ _vm.vm_id }} name={{ _vm.vm_name }} ip={{ _vm.vm_ip }} mac={{ _vm.vm_mac }}'
                   ' exists={{ _vm_already_exists }}'}},
        # The definition's own formula, rendered for the new index (vm_index was set by the advance)
        {'name': 'Matches the definition formula', 'ansible.builtin.assert': {'that': [
            "_vm.vm_mac == vm_definitions['test-vm'].vm_mac",
            "_vm.vm_id | int == vm_definitions['test-vm'].vm_id | int",
            "_vm.vm_name == vm_definitions['test-vm'].vm_name",
            "_vm.vm_ip == vm_definitions['test-vm'].vm_ip"]}},
    ], extra_vars={'vm_index': 0, 'vm_test_slot_base': 1300, 'vm_test_slot_count': 10,
                   'vm_test_ip_prefix': '10.99.13.', 'vm_test_ip_offset': 30,
                   'vm_test_gateway': '10.99.13.1', 'pve_pool_test_vlan': 1683,
                   'vault_vm_search_domain': 'example.test'})
    assert 'SLOT id=1303 name=test-vm3 ip=10.99.13.33 mac=02:00:00:00:13:03 exists=False' in out, out
    assert rc == 0, out

"""tasks/pve/restore_vm_image.yaml and tasks/pve/swap_restored_vm.yaml against a stand-in Proxmox API.

The stand-in keeps a small table of VMs and fails the test itself when two VMs with one address are on the network at the
same time: the one thing a restore beside a running VM must never do. Nothing talks to a real Proxmox host.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest

ROOT = Path(__file__).resolve().parents[2]
NET = 'virtio=02:00:00:00:03:00,bridge=vmbr0'
T0 = 1798614015      # 2026-12-30 01:00:15 in Chicago


def _bin(name):
    local = Path(sys.executable).parent / name
    return str(local) if local.exists() else shutil.which(name)


class Pve:
    def __init__(self):
        self.vms = {400: {'name': 'core', 'status': 'running', 'node': 'n1', 'pool': 'production',
                          'config': {'name': 'core', 'net0': NET, 'protection': 1}},
                    401: {'name': 'apps', 'status': 'running', 'node': 'n1', 'pool': 'production',
                          'config': {'name': 'apps', 'net0': 'virtio=02:00:00:00:03:01,bridge=vmbr0'}}}
        self.ha = [{'sid': 'vm:400', 'type': 'vm', 'state': 'started', 'max_restart': 3, 'digest': 'x'},
                   {'sid': 'vm:401', 'type': 'vm', 'state': 'started'}]
        self.images = [{'volid': 'pbs:backup/vm/400/new', 'vmid': 400, 'ctime': T0, 'size': 64 * 2**30, 'subtype': 'qemu',
                        'verification': {'state': 'ok'}},
                       {'volid': 'pbs:backup/vm/400/old', 'vmid': 400, 'ctime': T0 - 86400, 'size': 64 * 2**30,
                        'subtype': 'qemu'}]
        self.image_config = 'name: core\nnet0: %s\nonboot: 1\nprotection: 1\n#qmdump#map:scsi0\n' % NET
        self.avail = 200 * 2**30
        self.used = 8 * 2**30        # memory of the node
        self.agent = None            # what the guest agent answers: (action, form or query) -> (code, data)
        self.task_exit = {}          # task kind -> exit status
        self.stuck = False           # a shutdown ends OK, but the VM still runs
        self.slow_lists = 0          # so many image lists answer 596 first
        self.ignore_link = False     # the restore ignores link_down
        self.requests = 0
        self.writes = []
        self.clash = []

    def _check(self):
        for mac in {'02:00:00:00:03:00'}:
            live = [v for v, d in self.vms.items() if d['status'] == 'running' and mac in d['config'].get('net0', '')
                    and 'link_down=1' not in d['config']['net0']]
            if len(live) > 1:
                self.clash.append(live)

    def _upid(self, kind, vmid):
        return 'UPID:n1:0001:0002:6500:%s:%s:root@pam!ci:' % (kind, vmid)

    def handle(self, method, path, query, form):
        parts = path.split('/')
        self.requests += 1
        if method != 'GET':
            self.writes.append((method, path, form))
        if path == 'cluster/resources':
            if query.get('type') == 'node':
                return 200, [{'node': 'n1', 'status': 'online', 'maxmem': 64 * 2**30, 'mem': self.used, 'cpu': 0.1, 'maxcpu': 8}]
            return 200, [dict({'vmid': v, 'type': 'qemu', 'name': d['config']['name'], 'status': d['status'], 'node': 'n1'},
                              **({'pool': d['pool']} if d.get('pool') else {})) for v, d in self.vms.items()]
        if path == 'nodes/n1/storage/pbs/content':
            if self.slow_lists:
                self.slow_lists -= 1
                return 596, None
            return 200, [i for i in self.images if str(i['vmid']) == query.get('vmid')]
        if path == 'nodes/n1/vzdump/extractconfig':
            assert query['volume'] in [i['volid'] for i in self.images]
            return 200, self.image_config
        if path == 'nodes/n1/storage/replicated/status':
            return 200, {'avail': self.avail}
        if path == 'cluster/ha/resources':
            if method == 'POST':
                self.ha.append(dict(form, type='vm'))
                return 200, None
            return 200, self.ha
        if parts[:3] == ['cluster', 'ha', 'resources']:
            self.ha = [h for h in self.ha if h['sid'] != parts[3]]
            return 200, None
        if parts[0] == 'pools':
            self.vms[int(form['vms'])]['pool'] = parts[1]
            return 200, None
        if parts[2] == 'tasks':
            return 200, {'status': 'stopped', 'exitstatus': self.task_exit.get(parts[3].split(':')[5], 'OK')}
        if path == 'nodes/n1/qemu' and method == 'POST':
            vmid = int(form['vmid'])
            if vmid in self.vms:
                return 500, None
            cfg = {'name': 'core', 'net0': NET, 'onboot': 1, 'protection': 1}
            cfg.update({k: v for k, v in form.items() if k in ('name', 'onboot', 'protection', 'memory')
                        or (k.startswith('net') and not self.ignore_link)})
            if self.task_exit.get('qmrestore', 'OK') == 'OK':
                self.vms[vmid] = {'status': 'stopped', 'node': 'n1', 'config': cfg}
            return 200, self._upid('qmrestore', vmid)
        if method == 'DELETE' and len(parts) == 4:
            self.vms.pop(int(parts[3]), None)
            return 200, None
        vm = self.vms[int(parts[3])]
        if parts[4] == 'agent':
            assert vm['status'] == 'running'
            return self.agent(parts[5], form or query)
        if parts[4:] == ['config']:
            if method == 'PUT':
                vm['config'].update(form)
                self._check()
                return 200, None
            return 200, vm['config']
        if parts[4:] == ['status', 'current']:
            return 200, {'status': vm['status']}
        if parts[4:] == ['status', 'shutdown']:
            assert form == {'timeout': '180', 'forceStop': '1'}
            if not self.stuck:
                vm['status'] = 'stopped'
            return 200, self._upid('qmshutdown', parts[3])
        if parts[4:] == ['status', 'start']:
            if self.task_exit.get('qmstart', 'OK') == 'OK':
                vm['status'] = 'running'
            self._check()
            return 200, self._upid('qmstart', parts[3])
        raise AssertionError('stand-in: %s %s' % (method, path))


@pytest.fixture
def pve():
    state = Pve()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _do(self):
            url = urlparse(self.path)
            length = int(self.headers.get('Content-Length', 0) or 0)
            sent = self.rfile.read(length).decode()
            form = (json.loads(sent) if 'json' in self.headers.get('Content-Type', '')
                    else {k: v[0] for k, v in parse_qs(sent).items()}) if length else {}
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            code, data = state.handle(self.command, unquote(url.path).split('/api2/json/')[1], query, form)
            body = json.dumps({'data': data}).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_DELETE = _do

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.port = server.server_address[1]
    yield state
    server.shutdown()
    assert state.clash == [], 'two VMs with one address were on the network together'


def _play_vars(pve, extra):
    play_vars = {
        'ansible_python_interpreter': sys.executable, '_no_log': False,
        '_pve': {'base': 'http://127.0.0.1:%d/api2/json' % pve.port, 'auth': 'x', 'storage': 'replicated'},
        'pve_cluster': {'backup_job_defaults': {'storage': 'pbs'}}, 'vm_image_delay': 1, 'vm_image_retries': 3,
        'swap_ha_settle': 0, 'swap_check_port': pve.port, 'swap_boot_timeout': 3,
        '_ri_vmid': 400, '_ri_name': 'core', '_sw_name': 'core', '_sw_to': '450',
        '_sw_vm': {'vm_ip': '127.0.0.1', 'vm_protection': True},
        'ha_resources': [{'vmid': 400, 'name': 'core', 'state': 'started'}],
        'pve_pool_production': 'production', 'pve_pool_hosted': 'hosted', 'pve_pool_hosted_vmid_min': 800,
        'pve_pool_hosted_vmid_max': 899,
    }
    return dict(play_vars, **(extra or {}))


def _ansible(folder, *args):
    env = dict(os.environ, ANSIBLE_NOCOLOR='1', ANSIBLE_LOCALHOST_WARNING='false', COLUMNS='1000')
    env.pop('ANSIBLE_CONFIG', None)
    p = subprocess.run([_bin('ansible-playbook'), '-i', 'localhost,', '-c', 'local', *args], cwd=folder, env=env, capture_output=True,
                       text=True, timeout=100, check=False)
    return p.returncode, p.stdout + p.stderr


def _run(tmp_path, pve, name, extra=None, check=False):
    if not _bin('ansible-playbook'):
        pytest.skip('ansible-playbook not installed')
    for d in ('tasks', 'filter_plugins'):
        if not (tmp_path / d).exists():
            (tmp_path / d).symlink_to(ROOT / d)
    play = [{'hosts': 'localhost', 'connection': 'local', 'gather_facts': False, 'vars': _play_vars(pve, extra), 'tasks': [
        {'block': [{'ansible.builtin.include_tasks': 'tasks/pve/%s.yaml' % name}],
         'always': [{'ansible.builtin.debug': {'msg': "STEP={{ _sw_step | default('') }}"}}]}]}]
    (tmp_path / 'play.yaml').write_text(json.dumps(play))
    return _ansible(tmp_path, 'play.yaml', *(['--check'] if check else []))


def _playbook(tmp_path, pve, given, check=False, semaphore=False):
    """restore_vm.yaml itself, with the alert and the log row written to a file. Returns (rc, output, [alert, row])."""
    if not _bin('ansible-playbook'):
        pytest.skip('ansible-playbook not installed')
    sink = tmp_path / 'sink'
    sink.write_text('')
    if not (tmp_path / 'tasks').exists():
        (tmp_path / 'filter_plugins').symlink_to(ROOT / 'filter_plugins')
        for d in ('common', 'pve', 'restore'):
            (tmp_path / 'tasks' / d).mkdir(parents=True)
        for d, names in (('pve', ['restore_vm_image', 'swap_restored_vm', 'pve_api_call', 'wait_task', 'resolve_pve_node']),
                         ('restore', ['confirm_target'])):
            for n in names:
                (tmp_path / 'tasks' / d / (n + '.yaml')).symlink_to(ROOT / 'tasks' / d / (n + '.yaml'))
        for path, line in (('common/notify', '{{ {"status": discord_status, "text": discord_fields[0].value} | to_json }}'),
                           ('restore/log_restore', '{{ {"status": restore_status, "op": restore_operation} | to_json }}')):
            (tmp_path / 'tasks' / (path + '.yaml')).write_text(json.dumps([{
                'name': path, 'ansible.builtin.lineinfile': {'path': str(sink), 'line': line, 'create': True}}]))
        for path in ('common/pre_task_assertions', 'pve/resolve_pve_api'):
            (tmp_path / 'tasks' / (path + '.yaml')).write_text('[]\n')
        shutil.copy(ROOT / 'restore_vm.yaml', tmp_path)
    core = {'vm_id': 400, 'vm_name': 'core', 'vm_ip': '127.0.0.1', 'vm_hostname': 'core.test', 'vm_protection': True,
            'backup': {'pbs': 'pool'}, 'stacks': ['databases']}
    extra = _play_vars(pve, {'vm_definitions': {'core': core, 'sandbox': dict(core, backup={'none': 'x'})},
                             'controller_fqdn': 'ctl', 'discord_color_success': 1, 'discord_color_failure': 2,
                             '_is_semaphore': semaphore})
    for name in ('_ri_vmid', '_ri_name', '_sw_name', '_sw_to', '_sw_vm'):
        del extra[name]         # the playbook's own to give
    (tmp_path / 'extra.json').write_text(json.dumps(dict(extra, **given)))
    rc, out = _ansible(tmp_path, 'restore_vm.yaml', '-e', '@extra.json', *(['--check'] if check else []))
    return rc, out, [json.loads(line) for line in sink.read_text().splitlines()]


# ── The restore beside ───────────────────────────────────────────────

def test_restores_beside_the_running_vm_without_network_and_touches_nothing_else(tmp_path, pve):
    before = json.dumps(pve.vms, sort_keys=True)
    rc, out = _run(tmp_path, pve, 'restore_vm_image')
    assert rc == 0, out
    assert pve.writes == [('POST', 'nodes/n1/qemu', {
        'vmid': '450', 'archive': 'pbs:backup/vm/400/new', 'storage': 'replicated', 'start': '0', 'name': 'core-restored',
        'onboot': '0', 'protection': '0', 'net0': NET + ',link_down=1'})]
    new = pve.vms.pop(450)
    assert new['status'] == 'stopped' and json.dumps(pve.vms, sort_keys=True) == before


def test_a_lost_vm_comes_back_under_its_own_number_and_a_day_can_be_named(tmp_path, pve):
    del pve.vms[400]
    pve.slow_lists = 2
    rc, out = _run(tmp_path, pve, 'restore_vm_image', {'restore_date': '2026-12-29'})
    assert rc == 0, out
    assert pve.writes[0][2]['vmid'] == '400' and pve.writes[0][2]['archive'] == 'pbs:backup/vm/400/old'


@pytest.mark.parametrize('case,why', [
    ('no image', 'There is no usable image of core (VM 400) of 2026-01-01'),
    ('other vm', "is of 'web', not of core"),
    ('no space', 'is free. Nothing was changed'),
    ('pbs down', 'could not list the images on PBS (HTTP 596)'),
])
def test_refuses_before_it_changes_anything(tmp_path, pve, case, why):
    extra = {}
    if case == 'no image':
        extra['restore_date'] = '2026-01-01'
    elif case == 'other vm':
        pve.image_config = 'name: web\n'
    elif case == 'no space':
        pve.avail = 2**30
    else:
        pve.slow_lists = 99
    rc, out = _run(tmp_path, pve, 'restore_vm_image', extra)
    assert rc != 0 and why in ' '.join(out.split()), out
    assert pve.writes == []


def test_check_mode_decides_and_restores_nothing(tmp_path, pve):
    rc, out = _run(tmp_path, pve, 'restore_vm_image', check=True)
    assert rc == 0 and 'to VM 450 (core-restored) on n1' in out, out
    assert pve.writes == []


@pytest.mark.parametrize('case,why', [('failed', 'ended with exitstatus broken pipe'), ('plugged in', 'Do NOT start it')])
def test_a_restore_that_went_wrong_fails_the_run(tmp_path, pve, case, why):
    if case == 'failed':
        pve.task_exit['qmrestore'] = 'broken pipe'
    else:
        pve.ignore_link = True
    rc, out = _run(tmp_path, pve, 'restore_vm_image')
    assert rc != 0 and why in ' '.join(out.split()), out


# ── The swap ─────────────────────────────────────────────────────────

def _beside(pve, vmid=450, name='core-restored'):
    pve.vms[vmid] = {'status': 'stopped', 'node': 'n1',
                     'config': {'name': name, 'net0': NET + ',link_down=1', 'onboot': 0, 'protection': 0}}


def test_swap_and_the_way_back(tmp_path, pve):
    _beside(pve)
    rc, out = _run(tmp_path, pve, 'swap_restored_vm')
    assert rc == 0 and 'STEP=done' in out, out
    old, new = pve.vms[400], pve.vms[450]
    assert (old['status'], old['config']['name'], old['config']['net0']) == ('stopped', 'core-broken', NET + ',link_down=1')
    assert (new['status'], new['config']['name'], new['config']['net0']) == ('running', 'core', NET)
    assert new['pool'] == 'production' and new['config']['protection'] == '1'
    assert [h['sid'] for h in pve.ha] == ['vm:401', 'vm:450']
    assert pve.ha[-1] == {'sid': 'vm:450', 'type': 'vm', 'state': 'started', 'max_restart': '3'}

    rc, out = _run(tmp_path, pve, 'swap_restored_vm', {'_sw_to': '400'})
    assert rc == 0, out
    assert (old['status'], old['config']['name'], old['config']['net0']) == ('running', 'core', NET)
    assert (new['status'], new['config']['name']) == ('stopped', 'core-broken')
    assert [h['sid'] for h in pve.ha] == ['vm:401', 'vm:400']


def test_swap_for_a_lost_vm_uses_the_defined_ha_and_the_production_pool(tmp_path, pve):
    del pve.vms[400]
    pve.ha = []
    _beside(pve, 400)
    rc, out = _run(tmp_path, pve, 'swap_restored_vm', {'_sw_to': '400'})
    assert rc == 0, out
    assert pve.vms[400]['status'] == 'running' and pve.vms[400]['pool'] == 'production'
    assert [h['sid'] for h in pve.ha] == ['vm:400']


def test_the_copy_stays_off_while_the_old_vm_still_runs(tmp_path, pve):
    _beside(pve)
    pve.stuck = True
    rc, out = _run(tmp_path, pve, 'swap_restored_vm')
    assert rc != 0 and 'VM 450 stays off' in out, out
    assert pve.vms[450]['status'] == 'stopped' and 'link_down=1' in pve.vms[450]['config']['net0']


def test_a_swap_that_stopped_halfway_is_finished_by_the_next_run(tmp_path, pve):
    _beside(pve)
    pve.task_exit['qmstart'] = 'no memory'
    rc, out = _run(tmp_path, pve, 'swap_restored_vm')
    assert rc != 0 and 'STEP=VM 400 is off and called core-broken' in out, out
    pve.task_exit = {}
    # the name went to the copy before its start failed: it already is core
    rc, out = _run(tmp_path, pve, 'swap_restored_vm')
    assert rc == 0, out
    assert pve.vms[450]['status'] == 'running' and [h['sid'] for h in pve.ha] == ['vm:401', 'vm:450']


@pytest.mark.parametrize('to,why', [('401', 'called apps'), ('499', 'there is no VM 499'), ('400', 'already is core')])
def test_swap_refuses_any_other_vm(tmp_path, pve, to, why):
    _beside(pve)
    rc, out = _run(tmp_path, pve, 'swap_restored_vm', {'_sw_to': to})
    assert rc != 0 and why in out, out
    assert pve.writes == []


# ── The playbook around them ─────────────────────────────────────────

def test_the_two_runs_of_the_playbook(tmp_path, pve):
    rc, out, (alert, row) = _playbook(tmp_path, pve, {'vm_name': 'core', 'confirm': 'core'})
    assert rc == 0, out
    assert (alert['status'], row) == ('successful', {'status': 'success', 'op': 'restore'})
    assert 'The image of 2026-12-30_010015 is VM 450 (core-restored) on n1' in alert['text']
    assert 'swap_to=450' in alert['text'] and pve.vms[400]['status'] == 'running'

    rc, out, (alert, row) = _playbook(tmp_path, pve, {'vm_name': 'core', 'confirm': 'core', 'swap_to': 450})
    assert rc == 0, out
    assert (alert['status'], row) == ('successful', {'status': 'success', 'op': 'swap'})
    assert 'VM 450 is core now' in alert['text'] and 'the way back is swap_to=400' in alert['text']
    assert 'set vmid: 450 for core in vars/definitions/hosts.yaml' in alert['text']


def test_a_failed_swap_says_where_it_stands_and_how_to_go_on(tmp_path, pve):
    _beside(pve)
    pve.task_exit['qmstart'] = 'no memory'
    rc, out, (alert, row) = _playbook(tmp_path, pve, {'vm_name': 'core', 'confirm': 'core', 'swap_to': '450'})
    assert rc != 0, out
    assert (alert['status'], row['status']) == ('failed', 'failed')
    assert 'no memory' in alert['text'] and 'VM 400 is off and called core-broken' in alert['text']
    assert 'go back with swap_to=400' in alert['text']


@pytest.mark.parametrize('given,why', [
    ({}, 'does not say what to overwrite'),
    ({'vm_name': 'core'}, 'add -e confirm=core'),
    ({'vm_name': 'core', 'confirm': '450', 'swap_to': '450'}, 'add -e confirm=core'),
    ({'vm_name': 'sandbox', 'confirm': 'sandbox'}, "'sandbox' is not a VM with a nightly image. Valid: core"),
    ({'vm_name': 'core', 'confirm': 'core', 'swap_to': 'core-restored'}, 'swap_to must be a VM number'),
    ({'vm_name': 'core', 'confirm': 'core', 'swap_to': '450', 'semaphore': True}, 'so it cannot run this swap'),
])
def test_the_playbook_refuses(tmp_path, pve, given, why):
    _beside(pve)
    semaphore = given.pop('semaphore', False)
    rc, out, told = _playbook(tmp_path, pve, given, semaphore=semaphore)
    assert rc != 0 and why in ' '.join(out.split()), out
    assert pve.requests == 0 and told == []


def test_swap_in_check_mode_changes_nothing(tmp_path, pve):
    _beside(pve)
    rc, out = _run(tmp_path, pve, 'swap_restored_vm', check=True)
    assert rc == 0 and 'takes over' in out, out
    assert pve.writes == []

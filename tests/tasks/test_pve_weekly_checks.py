"""The weekly Proxmox / PBS checks (maintain_health CHECK 42-45; maintain_pve.yaml Plays 3, 4, 6 and 7 until
remediation #32), run for real in ansible-playbook against a fake PVE API.

The move must leave every row and alert as it was: the same maintenance row (application, subtype, hostname, type,
status) and the same Discord alert (name, operation, author, detail, fields), so Needs Attention, its alert_log
detail and the next run's clearing see no difference. The expected values below are what the old maintain_pve plays
produced for the same input (checked once against those plays before they were deleted). The tests also pin the
weekly gate (tasks/health/setup_weekly_checks.yaml) and the PBS task window, which now starts where the last logged
run ended.

Nothing real is touched: the PVE API is a local HTTP server, proxmox-backup-manager a stub on PATH,
ansible.mariadb.mariadb_query a stub module that answers from a file, and tasks/common/notify.yaml and log_mariadb.yaml
are replaced by stubs that record their vars.
"""

import copy
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
HEALTH = yaml.safe_load((ROOT / 'group_vars' / 'all' / '40_health.yaml').read_text())
CTRL = 'controller.lan'
PBS = 'localhost'          # the harness's one host is also the PBS host
DAY = 86400
NOW = int(time.time())

# ── the fake cluster ──────────────────────────────────────────────────────────
VMS = [
    {'vmid': 100, 'name': 'web', 'node': 'pve1', 'type': 'qemu', 'template': 0},
    {'vmid': 101, 'name': 'db', 'node': 'pve2', 'type': 'qemu', 'template': 0},
    {'vmid': 102, 'name': 'tmpl', 'node': 'pve1', 'type': 'qemu', 'template': 1},
    {'vmid': 103, 'name': 'busy', 'node': 'pve2', 'type': 'qemu', 'template': 0},
    {'vmid': 104, 'name': 'off', 'node': 'pve3', 'type': 'qemu', 'template': 0},
    {'vmid': 105, 'name': 'excluded', 'node': 'pve3', 'type': 'qemu', 'template': 0},
    {'vmid': 200, 'name': 'ct', 'node': 'pve1', 'type': 'lxc', 'template': 0},
    {'vmid': 300, 'node': 'pve9', 'type': 'qemu', 'status': 'unknown'},      # what PVE says of a guest of a node that is off
]
GB = 1024 ** 3
CONFIGS = {
    100: {'net0': 'virtio=BC:24:11:00:00:01,bridge=vmbr0', 'memory': '4096'},
    101: {'net0': 'virtio=BC:24:11:00:00:02,bridge=vmbr0,tag=20', 'memory': 2048, 'unused0': 'ceph:vm-101-disk-1',
          'unused1': 'ceph:vm-101-disk-2'},
    102: {'net0': 'virtio=BC:24:11:00:00:03,bridge=vmbr0', 'unused0': 'ceph:base-102-disk-1'},
    103: {'net0': 'virtio=BC:24:11:00:00:04,bridge=vmbr0', 'memory': 8192, 'unused3': 'local:vm-103-disk-3'},
    104: {'net0': 'virtio=BC:24:11:00:00:05,bridge=vmbr0', 'memory': 1024},
    105: {'net0': 'virtio=BC:24:11:00:00:06,bridge=vmbr0', 'memory': 1024},
}
SNAPSHOTS = {
    100: [{'name': 'current'}, {'name': 'old1', 'snaptime': NOW - 20 * DAY - 3600},
          {'name': 'new1', 'snaptime': NOW - 2 * DAY}],
    101: [{'name': 'current'}, {'name': 'pre-upgrade', 'snaptime': NOW - 30 * DAY - 3600}, {'name': 'nodate'}],
    102: [{'name': 'current'}],
    104: [{'name': 'current'}],
    105: [{'name': 'current'}],
}
RRD = {
    # 2 % CPU, 0.5 GB of the 4 GB config (the RRD still says 8 GB max: the config wins) -> flagged
    100: [{'cpu': 0.02, 'mem': 0.5 * GB, 'maxmem': 8 * GB}, {'cpu': None}, {'time': 1}],
    103: [{'cpu': 0.50, 'mem': 1 * GB, 'maxmem': 8 * GB}],       # busy -> not flagged
    104: [{'cpu': None}, {}],                                      # off all month -> not flagged
}
# 103's snapshot endpoint and 104's RRD fail: the check carries on (ignore_errors), as it always did
FAIL = {'/nodes/pve2/qemu/103/snapshot', '/nodes/pve3/qemu/104/rrddata'}

PBS_TASKS = [
    {'type': 'backup', 'id': 'vm/100', 'status': 'OK', 'endtime': NOW - DAY},
    {'type': 'garbage_collection', 'id': 'store1', 'status': 'error: no space left on device', 'endtime': NOW - 2 * DAY},
    {'type': 'syncjob', 'status': 'WARNINGS: 2', 'endtime': NOW - 3 * DAY},
    {'type': 'verify', 'id': 'store1', 'status': 'job errors', 'endtime': NOW - 7 * DAY - 6 * 3600},
    {'type': 'prune', 'id': 'store1', 'status': 'error: old', 'endtime': NOW - 9 * DAY},
    {'type': 'backup', 'id': 'vm/101', 'status': '', 'endtime': NOW - 3600},
    {'type': 'backup', 'id': 'vm/102', 'status': 'error: never ended'},
]


class _Api(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802 (http.server API)
        path = self.path.split('?')[0].removeprefix('/api2/json')
        parts = path.strip('/').split('/')
        body = None
        if path in FAIL:
            body = None
        elif path == '/cluster/resources':
            body = VMS
        elif len(parts) == 5 and parts[0] == 'nodes' and parts[2] == 'qemu':
            vmid, kind = int(parts[3]), parts[4]
            body = {'snapshot': SNAPSHOTS, 'config': CONFIGS, 'rrddata': RRD}.get(kind, {}).get(vmid)
            if body is None and kind == 'rrddata':
                body = []
        if body is None:
            self.send_response(500)
            self.end_headers()
            return
        data = json.dumps({'data': body}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope='module')
def api():
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield 'http://127.0.0.1:%d/api2/json' % server.server_address[1]
    server.shutdown()


# ── stubs ─────────────────────────────────────────────────────────────────────
STUB_NOTIFY = [{'name': 'Record the alert (test stub of tasks/common/notify.yaml)', 'ansible.builtin.set_fact': {
    '_rec': "{{ _rec | default([]) + [{'kind': 'notify', 'name': discord_name, 'operation': discord_operation, "
            "'status': discord_status, 'detail': discord_detail, 'color': discord_color | int, 'url': discord_url, "
            "'author': discord_author, 'fields': discord_fields, 'task_url': _semaphore_task_url | default('')}] }}"}}]
STUB_LOG = [{'name': 'Record the row (test stub of tasks/common/log_mariadb.yaml)', 'ansible.builtin.set_fact': {
    '_rec': "{{ _rec | default([]) + [{'kind': 'row', 'table': log_table, 'application': log_application, "
            "'hostname': log_hostname, 'type': log_type, 'subtype': log_subtype, 'status': log_status}] }}"}}]
STUB_TASK_URL = [{'name': 'Stub', 'ansible.builtin.set_fact': {'_semaphore_task_url': 'https://sem.test/task/7'}}]
STUB_NOOP = [{'name': 'Stub', 'ansible.builtin.meta': 'noop'}]
COMMON_STUBS = {'notify.yaml': STUB_NOTIFY, 'log_mariadb.yaml': STUB_LOG, 'resolve_semaphore_task.yaml': STUB_TASK_URL,
                'probe_logging_db.yaml': STUB_NOOP}

STUB_DB = '''#!/usr/bin/python
# Test stub of ansible.mariadb.mariadb_query: the maintenance ages come from $STUB_DB_AGES
# ({"<application>|<subtype>|<hostname>": secs_ago}).
import json
import os
from ansible.module_utils.basic import AnsibleModule


def main():
    m = AnsibleModule(argument_spec=dict(login_host=dict(), login_port=dict(), login_user=dict(),
                                         login_password=dict(no_log=True), login_db=dict(), query=dict(type='raw'),
                                         positional_args=dict(type='list', default=[])),
                      supports_check_mode=True)
    with open(os.environ['STUB_DB_AGES']) as f:
        ages = json.load(f)
    args = [str(a) for a in m.params['positional_args']]
    if 'GROUP BY' in m.params['query']:
        rows = [dict(zip(('application', 'subtype', 'hostname'), k.split('|')), secs_ago=v) for k, v in ages.items()]
    else:
        rows = [{'secs_ago': ages.get('|'.join(args))}]
    m.exit_json(changed=False, query_result=[rows], rowcount=[len(rows)])


main()
'''


def _ansible_playbook():
    local = Path(sys.executable).parent / 'ansible-playbook'
    return str(local) if local.exists() else shutil.which('ansible-playbook')


needs_ansible = pytest.mark.skipif(not _ansible_playbook(), reason='ansible-playbook not installed')


def build(tmp, root=ROOT):
    """A playbook dir whose tasks/ is the repo's, except the stubbed tasks/common files."""
    play = tmp / 'play'
    (play / 'tasks' / 'common').mkdir(parents=True)
    for d in ('filter_plugins', 'vars'):
        (play / d).symlink_to(root / d)
    for area in (root / 'tasks').iterdir():
        if area.name != 'common':
            (play / 'tasks' / area.name).symlink_to(area)
    for f in (root / 'tasks' / 'common').iterdir():
        dest = play / 'tasks' / 'common' / f.name
        if f.name in COMMON_STUBS:
            dest.write_text(yaml.safe_dump(COMMON_STUBS[f.name], sort_keys=False))
        else:
            dest.symlink_to(f)
    mod = tmp / 'collections' / 'ansible_collections' / 'ansible' / 'mariadb' / 'plugins' / 'modules'
    mod.mkdir(parents=True)
    (mod / 'mariadb_query.py').write_text(STUB_DB)
    (mod.parent.parent / 'MANIFEST.json').write_text(json.dumps({'collection_info': {
        'namespace': 'ansible', 'name': 'mariadb', 'version': '6.0.3'}}))
    bin_dir = tmp / 'bin'
    bin_dir.mkdir()
    pbm = bin_dir / 'proxmox-backup-manager'
    pbm.write_text('#!/bin/sh\ncat "%s"\n' % (tmp / 'pbs_tasks.json'))
    pbm.chmod(0o755)
    (tmp / 'inventory.ini').write_text('[pbs]\nlocalhost ansible_connection=local ansible_python_interpreter=%s\n'
                                       % sys.executable)
    return play


def run(tmp, plays, api, ages, extra=None):
    """Run ``plays`` (the stubs record into _rec on localhost) and return the records."""
    (tmp / 'ages.json').write_text(json.dumps(ages))
    (tmp / 'pbs_tasks.json').write_text(json.dumps(PBS_TASKS))
    env_vars = {'PATH': '%s:%s' % (tmp / 'bin', os.environ.get('PATH', '')), 'STUB_DB_AGES': str(tmp / 'ages.json')}
    out_file = tmp / 'records.json'
    plays = [dict(p, environment=env_vars) for p in plays] + [{
        'name': 'Save', 'hosts': 'localhost', 'gather_facts': False, 'tasks': [{
            'name': 'Save the records', 'ansible.builtin.copy': {
                'content': '{{ _rec | default([]) | to_json }}', 'dest': str(out_file)}}]}]
    path = tmp / 'play' / 'play.yaml'
    path.write_text(yaml.safe_dump(plays, sort_keys=False, allow_unicode=True))
    extra_vars = {
        'ansible_become': False, 'controller_fqdn': CTRL, 'semaphore_ext_url': 'https://sem.test',
        'discord_color_warning': 16753920, '_no_log': False, 'pve_api_base': api,
        'pve_api_auth': 'PVEAPIToken=test', 'pve_pool_exclude_vmids': [105],
        'vault_logging_db_host': 'db', 'vault_logging_db_port': 3306, 'vault_logging_db_user': 'u',
        # no_log masks the password inside every returned value: a short one ('p') would turn 'Snapshot' into
        # 'Sna********shot' in the stub's query result
        'vault_logging_db_password': 'stub-password-never-in-a-value', 'vault_logging_db_name': 'n',
        **{k: v for k, v in HEALTH.items() if k.startswith(('health_weekly', 'health_snapshot', 'health_pbs_task',
                                                             'rightsize_'))},
        **(extra or {})}
    env = dict(os.environ, ANSIBLE_LOCALHOST_WARNING='false', ANSIBLE_INVENTORY_UNPARSED_WARNING='false',
               ANSIBLE_NOCOLOR='1', ANSIBLE_RETRY_FILES_ENABLED='false',
               ANSIBLE_COLLECTIONS_PATH=str(tmp / 'collections'),
               ANSIBLE_FILTER_PLUGINS=str(tmp / 'play' / 'filter_plugins'))
    env.pop('ANSIBLE_CONFIG', None)
    cmd = [_ansible_playbook(), '-i', str(tmp / 'inventory.ini'), str(path), '-e', json.dumps(extra_vars)]
    proc = subprocess.run(cmd, cwd=tmp / 'play', env=env, capture_output=True, text=True, timeout=300, check=False)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    return json.loads(out_file.read_text())


def health_plays():
    """maintain_health's order: setup + CHECK 42-44 in Play 1 (localhost), CHECK 45 in Play 2 (the PBS host)."""
    inc = 'ansible.builtin.include_tasks'
    return [
        {'name': 'Play 1', 'hosts': 'localhost', 'gather_facts': True, 'gather_subset': ['!all', 'date_time'],
         'tasks': [{'name': 'Init', 'ansible.builtin.set_fact': {'maintenance_failed': False,
                                                                  '_semaphore_task_url': 'https://sem.test/task/7'}},
                   {'name': 'Setup', inc: 'tasks/health/setup_weekly_checks.yaml'},
                   {'name': 'CHECK 42', inc: 'tasks/health/42_pve_stale_snapshots.yaml'},
                   {'name': 'CHECK 43', inc: 'tasks/health/43_pve_unused_disks.yaml'},
                   {'name': 'CHECK 44', inc: 'tasks/health/44_pve_rightsize.yaml'}]},
        {'name': 'Play 2', 'hosts': 'pbs', 'gather_facts': False, 'tasks': [
            {'name': 'Facts', 'ansible.builtin.setup': {'gather_subset': ['!all', 'date_time', 'hardware']}},
            {'name': 'CHECK 45', inc: 'tasks/health/45_pbs_task_errors.yaml'}]},
    ]


def _due_ages(secs=7 * DAY + 3 * 3600):
    return {'Proxmox|Snapshot Check|' + CTRL: secs, 'Proxmox|Unused Disk Check|' + CTRL: secs,
            'Proxmox|Right-Size Check|' + CTRL: secs, 'PBS|Task Check|' + PBS: secs}


# ── what the old maintain_pve plays wrote for this input (before = after) ──────
WANT = [
    {'kind': 'notify', 'name': 'Proxmox', 'operation': 'Snapshot Check', 'status': 'warning',
     'detail': '2 snapshot(s) older than 14 days', 'color': 16753920, 'url': 'https://sem.test', 'author': CTRL,
     'fields': [{'name': 'Stale Snapshots (>14d)', 'value': 'web (100): old1 — 20d old\ndb (101): pre-upgrade — 30d old'}],
     'task_url': 'https://sem.test/task/7'},
    {'kind': 'row', 'table': 'maintenance', 'application': 'Proxmox', 'hostname': CTRL, 'type': 'Appliances',
     'subtype': 'Snapshot Check', 'status': 'warning'},
    {'kind': 'notify', 'name': 'Proxmox', 'operation': 'Unused Disk Check', 'status': 'warning',
     'detail': '2 VM(s) have unused detached disks', 'color': 16753920, 'url': 'https://sem.test', 'author': CTRL,
     'fields': [{'name': 'VMs with Unused Disks', 'value': 'db (101): unused0, unused1\nbusy (103): unused3'}],
     'task_url': 'https://sem.test/task/7'},
    {'kind': 'row', 'table': 'maintenance', 'application': 'Proxmox', 'hostname': CTRL, 'type': 'Appliances',
     'subtype': 'Unused Disk Check', 'status': 'warning'},
    {'kind': 'notify', 'name': 'Proxmox', 'operation': 'Right-Size Check', 'status': 'warning',
     'detail': '1 production VM(s) may be over-provisioned', 'color': 16753920, 'url': 'https://sem.test',
     'author': CTRL, 'fields': [{'name': 'Over-Provisioned VMs (CPU <10% AND Mem <30%)',
                                 'value': 'web (100): CPU 2.0% / Mem 12.5% (1-month avg)'}],
     'task_url': 'https://sem.test/task/7'},
    {'kind': 'row', 'table': 'maintenance', 'application': 'Proxmox', 'hostname': CTRL, 'type': 'Appliances',
     'subtype': 'Right-Size Check', 'status': 'warning'},
    {'kind': 'notify', 'name': 'PBS', 'operation': 'Task Check', 'status': 'warning',
     'detail': '2 task(s) with errors since the last check (7.1 days)', 'color': 16753920,
     'url': 'https://sem.test', 'author': PBS,
     'fields': [{'name': 'Failed Tasks (last 7.1d)',
                 'value': 'garbage_collection (store1): error: no space left on device\nsyncjob: WARNINGS: 2'}],
     'task_url': 'https://sem.test/task/7'},
    {'kind': 'row', 'table': 'maintenance', 'application': 'PBS', 'hostname': PBS, 'type': 'Appliances',
     'subtype': 'Task Check', 'status': 'warning'},
]


@needs_ansible
def test_rows_and_alerts_as_before(tmp_path, api):
    """Due checks write exactly the rows and alerts maintain_pve wrote (in the health run's order: PBS last)."""
    build(tmp_path)
    assert run(tmp_path, health_plays(), api, _due_ages()) == WANT


@needs_ansible
def test_not_due_writes_nothing(tmp_path, api):
    """Inside a week of the last logged run nothing runs: no rows, no alerts (the old weekly cadence)."""
    build(tmp_path)
    assert run(tmp_path, health_plays(), api, _due_ages(156 * 3600)) == []


@needs_ansible
def test_force_and_first_run(tmp_path, api):
    """health_weekly_checks_force runs them all at once; a check with no row yet runs, and PBS looks back the cap."""
    build(tmp_path)
    forced = run(tmp_path, health_plays(), api, _due_ages(3600), {'health_weekly_checks_force': True})
    # PBS last ran an hour ago, so its window holds only the task with no status: a success row, no alert
    assert forced == WANT[:6] + [dict(WANT[7], status='success')]
    first = run(tmp_path, health_plays(), api, {})
    pbs = [r for r in first if r['kind'] == 'notify' and r['name'] == 'PBS'][0]
    assert pbs['detail'] == '3 task(s) with errors since the last check (8.0 days)'


@needs_ansible
def test_clean_run_clears(tmp_path, api):
    """Nothing found = a success row under the same key (clears Needs Attention) and no alert."""
    build(tmp_path)
    saved = copy.deepcopy((SNAPSHOTS, CONFIGS, RRD, PBS_TASKS))
    try:
        SNAPSHOTS.clear()
        for v in CONFIGS.values():
            for k in [k for k in v if k.startswith('unused')]:
                del v[k]
        RRD.clear()
        PBS_TASKS.clear()
        rows = run(tmp_path, health_plays(), api, _due_ages())
    finally:
        SNAPSHOTS.update(saved[0])
        CONFIGS.clear()
        CONFIGS.update(saved[1])
        RRD.update(saved[2])
        PBS_TASKS.extend(saved[3])
    assert [r for r in rows if r['kind'] == 'notify'] == []
    assert [(r['application'], r['subtype'], r['hostname'], r['status']) for r in rows] == [
        ('Proxmox', 'Snapshot Check', CTRL, 'success'), ('Proxmox', 'Unused Disk Check', CTRL, 'success'),
        ('Proxmox', 'Right-Size Check', CTRL, 'success'), ('PBS', 'Task Check', PBS, 'success')]


def test_wired_into_maintain_health_not_maintain_pve():
    """maintain_health includes the setup and CHECK 42-45 (setup first, 45 in Play 2); maintain_pve no longer runs
    or logs them, and every check's alert operation stays equal to its row subtype (the alert_log join)."""
    plays = yaml.safe_load((ROOT / 'maintain_health.yaml').read_text())
    incs = [[t.get('ansible.builtin.include_tasks') for t in p['tasks']] for p in plays]
    p1, p2 = incs[0], incs[1]
    setup = p1.index('tasks/health/setup_weekly_checks.yaml')
    assert setup < p1.index('tasks/health/42_pve_stale_snapshots.yaml') < p1.index(
        'tasks/health/43_pve_unused_disks.yaml') < p1.index('tasks/health/44_pve_rightsize.yaml')
    assert 'tasks/health/45_pbs_task_errors.yaml' in p2
    pve = (ROOT / 'maintain_pve.yaml').read_text()
    for subtype in ('Snapshot Check', 'Task Check', 'Unused Disk Check', 'Right-Size Check'):
        assert subtype not in pve
    for f in ('42_pve_stale_snapshots', '43_pve_unused_disks', '44_pve_rightsize', '45_pbs_task_errors'):
        block = yaml.safe_load((ROOT / 'tasks' / 'health' / (f + '.yaml')).read_text())[0]
        notify = [t for t in block['block'] if t.get('ansible.builtin.include_tasks') == 'tasks/common/notify.yaml']
        log = [t for t in block['block'] if t.get('ansible.builtin.include_tasks') == 'tasks/common/log_mariadb.yaml']
        assert len(notify) == len(log) == 1
        assert notify[0]['vars']['discord_operation'] == log[0]['vars']['log_subtype'] == '{{ _wc_subtype }}'
        assert notify[0]['vars']['discord_name'] == log[0]['vars']['log_application'] == '{{ _wc_application }}'
        assert block['rescue'], f + ': a failed check must not stop the health run'

"""filter_plugins/pve.py: the filters and the call sites that use them (maintain_vm_hardware.yaml, maintain_pve.yaml).

Each case calls the filter, compares the result with the stored one (frozen() in conftest.py), and checks that the
playbook's own expression (read from the YAML) gives the same on the same inputs.
Input shapes follow the Proxmox API responses and the definitions files (anonymised).
"""

import copy

import pve
import pytest
import yaml
from conftest import ROOT, as_data, call_site, render

HW_KEYS = ['cores', 'sockets', 'memory', 'cpu']
DISK_FLAGS = {'discard': 'on', 'ssd': '1'}
APIS = {'cluster': {'base': 'https://cluster:8006/api2/json', 'auth': 'token-a'},
        'sentinel': {'base': 'https://sentinel:8006/api2/json', 'auth': 'token-b'}}

VM_DEFINITIONS = {
    'core': {'vm_id': 400, 'vm_cores': 4, 'vm_memory_mb': 8192, 'vm_cpu_type': 'host', 'vm_protection': True},
    'apps': {'vm_id': 401, 'vm_cores': 6, 'vm_sockets': 2, 'vm_memory_mb': '16384'},
    'sandbox': {'vm_id': 900, 'vm_cores': 2, 'vm_memory_mb': 4096, 'pve_target_node': 'sentinel',
                'vm_protection': 'no'},
    'runner': {'vm_id': 410, 'vm_cores': 8, 'vm_memory_mb': 8192, 'pve_target_node': 'cluster', 'vm_cpu_type': 'kvm64'},
    'elsewhere': {'vm_id': 420, 'vm_cores': 1, 'vm_memory_mb': 1024, 'pve_target_node': 'unknown-node',
                  'vm_cpu_type': 'x86-64-v2-AES'},
    'desktop': {'vm_id': 500, 'vm_cores': 2, 'vm_memory_mb': 2048},       # not in the cluster
    'template': {'vm_id': 9000},                                          # no vm_cores: not managed
    'notes': 'a non-mapping entry',
}
HOST_DEFINITIONS = {
    'pdm': {'vm_hostname': 'pdm.lan', 'vm_hardware': {'vmid': 602, 'cores': 2, 'sockets': 2, 'memory_mb': 4096,
                                                       'cpu_type': 'x86-64-v2-AES'}},
    'pbs': {'vm_hostname': 'pbs.lan', 'vm_hardware': {'vmid': 603, 'cores': 2, 'memory_mb': 2048}},
    'nas': {'vm_hostname': 'nas.lan'},
    'odd': None,
}
CLUSTER_RESULTS = [
    {'item': 'cluster', 'json': {'data': [
        {'vmid': 400, 'name': 'core', 'node': 'pve1', 'status': 'running'},
        {'vmid': 401, 'name': 'apps', 'node': 'pve2', 'status': 'running'},
        {'vmid': 410, 'name': 'runner', 'node': 'pve1', 'status': 'stopped'},
        {'vmid': 420, 'node': 'pve3', 'status': 'running'},                  # no name: falls back to the key
        {'vmid': 602, 'name': 'pdm', 'node': 'pve2', 'status': 'running'},
        {'vmid': '603', 'name': 'pbs', 'node': 'pve3', 'status': 'running'},  # vmid as a string
        {'vmid': 777, 'name': 'unmanaged', 'node': 'pve1', 'status': 'running'},
    ]}},
    {'item': 'sentinel', 'json': {'data': [
        {'vmid': 900, 'name': 'sandbox', 'node': 'sentinel', 'status': 'stopped'},
    ]}},
]


def _targets(names=()):
    return pve.vm_hardware_targets(VM_DEFINITIONS, HOST_DEFINITIONS, APIS, list(names), CLUSTER_RESULTS, 'host')


def _cfg(vmid, data):
    return {'item': {'vmid': vmid, 'what': 'config'}, 'json': {'data': data}}


def _pend(vmid, data):
    return {'item': {'vmid': vmid, 'what': 'pending'}, 'json': {'data': data}}


READS = [
    _cfg(400, {'cores': 4, 'sockets': 1, 'memory': '8192', 'cpu': 'cputype=host,flags=+aes', 'protection': 1,
               'scsi0': 'ceph:vm-400-disk-0,discard=on,size=32G,ssd=1', 'ide2': 'none,media=cdrom',
               'net0': 'virtio=BC:24:11:00:00:01,bridge=vmbr0'}),
    _pend(400, [{'key': 'cores', 'value': 4}, {'key': 'scsi0', 'value': 'ceph:vm-400-disk-0,discard=on,size=32G,ssd=1'}]),
    _cfg(401, {'cores': 4, 'sockets': 2, 'memory': 16384,
               'scsi0': 'ceph:vm-401-disk-0,size=64G', 'scsi1': 'ceph:vm-401-disk-1,discard=on,size=100G',
               'virtio0': 'local:vm-401-disk-2,ssd=0,iothread=1,discard=on', 'sata0': 'none,media=cdrom'}),
    _pend(401, [{'key': 'cores', 'value': 4, 'pending': 6},
                {'key': 'scsi0', 'value': 'ceph:vm-401-disk-0,size=64G',
                 'pending': 'ceph:vm-401-disk-0,size=64G,discard=on,ssd=1'},
                {'key': 'memory', 'value': 16384}, {'key': 'boot', 'value': 'order=scsi0', 'pending': 'order=net0'}]),
    _cfg(410, {'cores': '8', 'memory': 8192, 'cpu': 'kvm64', 'protection': 0}),
    _pend(410, []),
    _cfg(420, {'cores': 1, 'memory': 1024, 'cpu': 'x86-64-v2-AES', 'scsi0': 'ceph:vm-420-disk-0,ssd=1,discard=on'}),
    _pend(420, [{'key': 'delete', 'value': 'ide2'}]),
    _cfg(602, {'cores': 2, 'sockets': 2, 'memory': 4096, 'cpu': 'host', 'protection': '1'}),
    _pend(602, [{'key': 'sockets', 'value': 2, 'pending': 1}]),
    _cfg('603', {}),
    _pend('603', []),
    _cfg(900, {'sata0': 'local-zfs:vm-900-disk-0,size=40G', 'efidisk0': 'local-zfs:vm-900-disk-1,size=1M'}),
    _pend(900, []),
]


# ── vm_hardware_targets ─────────────────────────────────────────────────────────

TARGET_NAME_CASES = [[], ['apps', 'pdm'], ['sandbox'], ['desktop'], ['nothing-matches']]


@pytest.mark.parametrize('names', TARGET_NAME_CASES)
def test_vm_hardware_targets(names, frozen):
    variables = {'vm_definitions': VM_DEFINITIONS, 'host_definitions': HOST_DEFINITIONS, '_hw_apis': APIS,
                 '_hw_names': names, '_hw_cluster': {'results': CLUSTER_RESULTS}, 'pve_cpu_type': 'host'}
    want = frozen(_targets(names))
    assert as_data(render(call_site('maintain_vm_hardware.yaml', '_hw_targets', 'vm_hardware_targets'),
                          variables)) == want


def test_vm_hardware_targets_empty_definitions():
    assert pve.vm_hardware_targets({}, {}, APIS, [], [], 'host') == []


def test_vm_hardware_targets_unit():
    by_name = {t['name']: t for t in _targets()}
    assert sorted(by_name) == ['apps', 'core', 'elsewhere', 'pbs', 'pdm', 'runner', 'sandbox']
    assert by_name['core']['want'] == {'cores': 4, 'sockets': 1, 'memory': 8192, 'cpu': 'host', 'protection': 1}
    assert by_name['apps']['want'] == {'cores': 6, 'sockets': 2, 'memory': 16384, 'cpu': 'host'}   # the default type
    assert by_name['sandbox']['api'] == 'sentinel' and by_name['sandbox']['want']['protection'] == 0
    assert by_name['elsewhere']['api'] == 'cluster' and by_name['elsewhere']['vmname'] == 'elsewhere'
    assert by_name['pbs']['vmid'] == '603' and by_name['pbs']['want']['cpu'] == 'host'
    assert by_name['pdm']['want']['cpu'] == 'x86-64-v2-AES'   # its own type wins over the default


def test_vm_hardware_targets_missing_memory_fails_only_when_matched():
    defs = {'broken': {'vm_id': 400, 'vm_cores': 2}}
    assert pve.vm_hardware_targets(defs, {}, APIS, ['other'], CLUSTER_RESULTS, 'host') == []
    with pytest.raises(ValueError):
        pve.vm_hardware_targets(defs, {}, APIS, [], CLUSTER_RESULTS, 'host')


# ── vm_hardware_plan / vm_disk_flag_report ─────────────────────────────────────

FLAG_CASES = [DISK_FLAGS, {'discard': 'on', 'ssd': 1}, {'discard': 'on'}]


def _plan_vars(flags):
    return {'_hw_targets': _targets(), '_hw_reads': {'results': READS}, '_hw_hw_keys': HW_KEYS,
            '_hw_disk_re': pve.DISK_RE, 'pve_disk_flags': flags}


@pytest.mark.parametrize('flags', FLAG_CASES)
def test_vm_hardware_plan(flags, frozen):
    want = frozen(pve.vm_hardware_plan(_targets(), READS, HW_KEYS, pve.DISK_RE, flags))
    assert as_data(render(call_site('maintain_vm_hardware.yaml', '_hw_plan', 'vm_hardware_plan'),
                          _plan_vars(flags))) == want


@pytest.mark.parametrize('flags', FLAG_CASES)
def test_vm_disk_flag_report(flags, frozen):
    want = frozen(pve.vm_disk_flag_report(_targets(), READS, flags))
    assert as_data(render(call_site('maintain_vm_hardware.yaml', '_hw_disks', 'vm_disk_flag_report'),
                          _plan_vars(flags))) == want


def test_vm_hardware_plan_empty():
    assert pve.vm_hardware_plan([], [], HW_KEYS, pve.DISK_RE, DISK_FLAGS) == []
    assert pve.vm_disk_flag_report([], [], DISK_FLAGS) == []


def test_vm_hardware_plan_unit():
    plan = {p['name']: p for p in pve.vm_hardware_plan(_targets(), READS, HW_KEYS, pve.DISK_RE, DISK_FLAGS)}
    assert plan['core']['diff'] == {} and plan['core']['cur']['cpu'] == 'host'
    apps = plan['apps']
    # scsi0's queued pending value already has the flags; scsi1 lacks ssd; virtio0 has ssd=0 and keeps iothread
    assert apps['diff'] == {'cores': 6, 'cpu': 'host', 'scsi1': 'ceph:vm-401-disk-1,size=100G,discard=on,ssd=1',
                            'virtio0': 'local:vm-401-disk-2,iothread=1,discard=on,ssd=1'}
    assert apps['hw_diff'] == apps['diff']
    assert apps['pending'] == ['cores', 'scsi0']
    # protection applies at once, so it is drift but not hw_diff
    assert plan['sandbox']['cur'] == {'cores': 1, 'sockets': 1, 'memory': 0, 'cpu': 'kvm64', 'protection': 0}
    assert plan['pdm']['diff'] == {'cpu': 'x86-64-v2-AES'} and plan['pdm']['pending'] == ['sockets']
    assert plan['runner']['diff'] == {}


def test_vm_disk_flag_report_unit():
    rows = pve.vm_disk_flag_report(_targets(['apps']), READS, DISK_FLAGS)
    assert rows == [
        {'vmid': 401, 'name': 'apps', 'disk': 'scsi0', 'volume': 'ceph:vm-401-disk-0', 'missing': ['discard=on', 'ssd=1']},
        {'vmid': 401, 'name': 'apps', 'disk': 'scsi1', 'volume': 'ceph:vm-401-disk-1', 'missing': ['ssd=1']},
        {'vmid': 401, 'name': 'apps', 'disk': 'virtio0', 'volume': 'local:vm-401-disk-2', 'missing': ['ssd=1']},
    ]


# ── vm_hardware_left ────────────────────────────────────────────────────────────

INVENTORY_ALL = ['core.lan', 'apps.lan', 'apps-old.lan', 'pdm', 'sandbox.lan', 'runner2.lan']


def _plan():
    return pve.vm_hardware_plan(_targets(), READS, HW_KEYS, pve.DISK_RE, DISK_FLAGS)


LEFT_CASES = [
    (False, False, []),
    (True, False, []),
    (True, True, ['apps']),
    (False, True, ['apps']),          # restart without apply restarts nothing
    (True, True, ['apps', 'pdm', 'sandbox']),
    ('yes', 'no', []),                # the call site applies | bool
]


@pytest.mark.parametrize('apply,restart,restarted', LEFT_CASES)
def test_vm_hardware_left(apply, restart, restarted, frozen):
    plan = _plan()
    restart_list = [p for p in plan if p['name'] in restarted]
    variables = {'_hw_plan': plan, 'hw_apply': apply, 'hw_restart': restart, '_hw_restart_list': restart_list,
                 'groups': {'all': INVENTORY_ALL}, '_hw_disk_re': pve.DISK_RE, 'pve_disk_flags': DISK_FLAGS,
                 'ansible_check_mode': False}
    bool_apply, bool_restart = apply in (True, 'yes'), restart in (True, 'yes')
    want = frozen(pve.vm_hardware_left(plan, bool_apply, bool_restart, restart_list, INVENTORY_ALL, pve.DISK_RE,
                                       DISK_FLAGS))
    assert as_data(render(call_site('maintain_vm_hardware.yaml', '_hw_left', 'vm_hardware_left'), variables)) == want
    # A dry run wrote nothing, so everything is still different
    dry = render(call_site('maintain_vm_hardware.yaml', '_hw_left', 'vm_hardware_left'), dict(variables, ansible_check_mode=True))
    assert as_data(dry) == as_data(pve.vm_hardware_left(plan, False, False, [], INVENTORY_ALL, pve.DISK_RE, DISK_FLAGS))


def test_vm_hardware_left_unit():
    left = {p['name']: p for p in pve.vm_hardware_left(_plan(), False, False, [], INVENTORY_ALL, pve.DISK_RE,
                                                        DISK_FLAGS)}
    assert left['apps']['host'] == 'apps.lan'          # not apps-old.lan
    assert left['pdm']['host'] == 'pdm'
    assert left['runner']['host'] == 'runner'          # runner2.lan is another host: falls back to the name
    assert left['apps']['left'] == ['cores', 'cpu', 'scsi1', 'virtio0', 'scsi0']
    assert left['apps']['lines'] == [
        'cores: 4 -> 6 (written, applies at the next restart)',
        'cpu: kvm64 -> host',
        'scsi1: needs discard=on, ssd=1',
        'virtio0: needs discard=on, ssd=1',
        'scsi0: needs discard=on, ssd=1 (written, applies at the next restart)',
    ]
    assert left['core']['left'] == [] and left['core']['lines'] == []
    # a queued pending change of a wanted key reads live -> wanted even when they already agree
    assert left['pdm']['lines'] == ['cpu: host -> x86-64-v2-AES',
                                    'sockets: 2 -> 2 (written, applies at the next restart)']
    restarted = pve.vm_hardware_left(_plan(), True, True, [{'vmid': 401}], INVENTORY_ALL, pve.DISK_RE, DISK_FLAGS)
    assert [p['left'] for p in restarted if p['name'] == 'apps'] == [[]]


@pytest.mark.parametrize('status,apply,waits', [('running', True, True), ('stopped', True, False),
                                                ('stopped', False, True)])
def test_a_vm_that_is_off_has_nothing_left_after_the_write(status, apply, waits):
    plan = [dict(p, status=status) for p in _plan() if p['name'] == 'apps']
    left = pve.vm_hardware_left(plan, apply, False, [], INVENTORY_ALL, pve.DISK_RE, DISK_FLAGS)[0]
    assert bool(left['left']) is waits and bool(left['lines']) is waits


# ── vm_build_only_drift ─────────────────────────────────────────────────────────

BUILD_DEF = {'vm_id': 410, 'vm_cores': 8, 'vm_mac': '02:00:00:00:00:0a', 'vm_disk_gb': 40, 'vm_onboot': True,
             'vm_cpu_units': 50, 'vnc_display': 80, 'pve_target_node': 'pve1'}
BUILD_CFG = {'net0': 'virtio=02:00:00:00:00:0A,bridge=vmbr0,firewall=1', 'onboot': 1, 'cpuunits': '50',
             'args': '-vnc 0.0.0.0:80', 'scsi0': 'ceph:vm-410-disk-0,discard=on,size=40G,ssd=1'}


def _build_drift(cfg=None, definition=None, ha=(), left=()):
    item = {'name': 'runner', 'vmid': 410, 'node': 'pve1', 'left': list(left), 'lines': ['x'] * len(left)}
    live = {k: v for k, v in dict(BUILD_CFG, **(cfg or {})).items() if v is not None}
    want = {k: v for k, v in dict(BUILD_DEF, **(definition or {})).items() if v is not None}
    reads = [{'item': {'vmid': 410, 'what': 'config'}, 'json': {'data': live}}]
    return pve.vm_build_only_drift([item], {'runner': want}, reads, 'vmbr0', 'ceph', list(ha))[0]


def test_vm_build_only_drift_in_sync():
    assert _build_drift() == {'name': 'runner', 'vmid': 410, 'node': 'pve1', 'left': [], 'lines': [],
                              'apply_helps': False}


@pytest.mark.parametrize('cfg,definition,key', [
    ({'onboot': None}, None, 'onboot'),
    ({'cpuunits': None}, None, 'cpuunits'),
    ({'net0': 'virtio=02:00:00:00:00:0B,bridge=vmbr0'}, None, 'net0 MAC'),
    ({'net0': 'virtio=02:00:00:00:00:0A,bridge=vmbr1'}, None, 'net0 bridge'),
    ({'net0': 'virtio=02:00:00:00:00:0A,bridge=vmbr0,tag=12'}, None, 'net0 VLAN'),
    (None, {'vm_vlan_tag': 12}, 'net0 VLAN'),
    ({'args': None}, None, 'args'),
    (None, {'vnc_display': None}, 'args'),
    ({'scsi0': 'local:vm-410-disk-0,size=40G'}, None, 'scsi0 storage'),
    ({'scsi0': 'ceph:vm-410-disk-0,size=3584M'}, None, 'scsi0 size'),
    (None, {'pve_target_node': 'pve2'}, 'node'),
])
def test_vm_build_only_drift_finds_each_setting(cfg, definition, key):
    got = _build_drift(cfg, definition)
    assert got['left'] == [key]
    assert len(got['lines']) == 1 and got['lines'][0].startswith(key + ': ')
    assert got['apply_helps'] is False


def test_vm_build_only_drift_leaves_out_what_is_not_managed():
    # unset in the definition: start on boot and CPU weight stay the VM's own; 'auto' and HA guests may run anywhere
    assert _build_drift({'onboot': 1, 'cpuunits': 10}, {'vm_onboot': None, 'vm_cpu_units': None})['left'] == []
    assert _build_drift(None, {'pve_target_node': 'auto'})['left'] == []
    assert _build_drift(None, {'pve_target_node': 'pve2'}, ha=['410'])['left'] == []


def test_vm_build_only_drift_keeps_the_hardware_drift():
    got = _build_drift({'args': None}, left=['cores'])
    assert got['left'] == ['cores', 'args'] and got['apply_helps'] is True
    pdm = {'name': 'pdm', 'vmid': 602, 'node': 'pve2', 'left': [], 'lines': []}       # a host, not in vm_definitions
    assert pve.vm_build_only_drift([pdm], {}, [], 'vmbr0', 'ceph', []) == [dict(pdm, apply_helps=False)]


# ── lxc_config_plan / lxc_config_left ──────────────────────────────────────────

APPLY_KEYS = ['cores', 'memory', 'swap', 'onboot', 'hostname', 'nameserver']
NET_KEYS = ['name', 'bridge', 'firewall', 'hwaddr', 'ip', 'gw']
RULE_KEYS = ['type', 'action', 'iface', 'source', 'proto', 'dport']

CT = {
    'name': 'bgw_syslog', 'node': 'sentinel', 'vmid': 950, 'host': 'bgw-syslog.lan',
    'base': 'https://sentinel:8006/api2/json', 'auth': 'token-b',
    'spec': {'vmid': 950, 'cores': 1, 'memory': 512, 'swap': 0, 'onboot': 1, 'hostname': 'bgw-syslog',
             'nameserver': '10.0.0.1', 'rootfs': 'local-zfs:8', 'features': 'nesting=1',
             'net0': 'name=eth0,bridge=vmbr0,firewall=1,hwaddr=BC:24:11:00:00:01,ip=10.0.0.5/24,gw=10.0.0.1,type=veth'},
    'fw': {'enable': 1, 'policy_in': 'DROP', 'policy_out': 'ACCEPT', 'rules': [
        {'type': 'in', 'action': 'ACCEPT', 'source': '10.0.0.0/24', 'proto': 'udp', 'dport': '514'},
        {'type': 'in', 'action': 'ACCEPT', 'iface': 'net0', 'proto': 'tcp', 'dport': 22, 'comment': 'ssh'},
    ]},
    'backup': {'schedule': 'sun 01:00', 'storage': 'pbs'},
}
CT_PLAIN = {'name': 'plain', 'node': 'pve1', 'vmid': 951, 'host': 'plain', 'base': 'https://cluster:8006/api2/json',
            'auth': 'token-a', 'spec': {'vmid': 951, 'cores': 2, 'onboot': True}, 'fw': {}, 'backup': {}}

LIVE_CFG = {'cores': 1, 'memory': 512, 'swap': 0, 'onboot': 1, 'hostname': 'bgw-syslog', 'nameserver': '10.0.0.1',
            'rootfs': 'local-zfs:subvol-950-disk-0,size=8G', 'features': 'nesting=1',
            'net0': 'name=eth0,bridge=vmbr0,firewall=1,hwaddr=bc:24:11:00:00:01,ip=10.0.0.5/24,gw=10.0.0.1,type=veth'}
LIVE_JOBS = [{'id': 'backup-a1', 'vmid': '949,950', 'schedule': 'sun 01:00', 'storage': 'pbs', 'enabled': 1},
             {'id': 'backup-b2', 'vmid': '9500', 'schedule': 'daily', 'storage': 'local'}]
LIVE_FW = {'ct': {'enable': 1, 'policy_in': 'DROP', 'policy_out': 'ACCEPT'},
           'rules': [{'pos': 1, 'type': 'in', 'action': 'ACCEPT', 'iface': 'net0', 'proto': 'tcp', 'dport': '22',
                      'enable': 1},
                     {'pos': 0, 'type': 'in', 'action': 'ACCEPT', 'source': '10.0.0.0/24', 'proto': 'udp',
                      'dport': '514', 'enable': 1}],
           'dc': {'enable': 1}, 'node': {'enable': 0}}
FW_PATHS = [{'key': 'ct', 'path': '/nodes/NODE/lxc/VMID/firewall/options'},
            {'key': 'rules', 'path': '/nodes/NODE/lxc/VMID/firewall/rules'},
            {'key': 'dc', 'path': '/cluster/firewall/options'},
            {'key': 'node', 'path': '/nodes/NODE/firewall/options'}]


def _lxc_inputs(cfg=None, jobs=None, fw=None, ct=None, plain_cfg=None):
    ct = ct or CT
    targets = [ct, CT_PLAIN]
    cfg_results = [{'item': ct, 'json': {'data': LIVE_CFG if cfg is None else cfg}},
                   {'item': CT_PLAIN, 'json': {'data': plain_cfg if plain_cfg is not None else {'cores': 2}}}]
    job_results = [{'item': ct, 'json': {'data': LIVE_JOBS if jobs is None else jobs}},
                   {'item': CT_PLAIN, 'failed': True, 'msg': 'HTTP 403'}]
    fw = LIVE_FW if fw is None else fw
    fw_results = []
    for p in FW_PATHS:
        res = {'item': [ct, p]}
        if p['key'] in fw:
            res['json'] = {'data': fw[p['key']]}
        fw_results.append(res)
    return targets, cfg_results, job_results, fw_results


def _changed(base, **kw):
    out = copy.deepcopy(base)
    out.update(kw)
    return out


LXC_CASES = {
    'in-sync': {},
    'spec-drift': {'cfg': _changed(LIVE_CFG, cores=2, memory='1024', hostname='old', features='',
                                   rootfs='local-zfs:subvol-950-disk-0,size=4G',
                                   net0='name=eth1,bridge=vmbr1,hwaddr=BC:24:11:00:00:02,ip=dhcp,type=veth')},
    'spec-unset': {'cfg': {'rootfs': 'local-zfs:subvol-950-disk-0'}},
    'no-backup-job': {'jobs': [{'id': 'other', 'vmid': '9501', 'schedule': 'sun 01:00', 'storage': 'pbs',
                                'enabled': 1}, {'id': 'all', 'all': 1, 'schedule': 'sat', 'storage': 'pbs'}]},
    'backup-job-wrong': {'jobs': [{'id': 'a', 'vmid': '950', 'schedule': 'daily', 'storage': 'pbs', 'enabled': 1},
                                  {'id': 'b', 'vmid': '1,950', 'schedule': 'sun 01:00', 'storage': 'pbs'}]},
    'backup-job-disabled': {'jobs': [{'id': 'a', 'vmid': 950, 'schedule': 'sun 01:00', 'storage': 'pbs',
                                      'enabled': 0}]},
    'jobs-empty': {'jobs': []},
    'fw-drift': {'fw': {'ct': {'policy_in': 'ACCEPT'}, 'rules': [], 'dc': {'enable': 0}, 'node': {'enable': 1}}},
    'fw-node-on': {'fw': {'ct': LIVE_FW['ct'], 'rules': LIVE_FW['rules'], 'dc': {'enable': 1}, 'node': {}}},
    'fw-unreadable': {'fw': {}},
    'fw-rule-disabled': {'fw': _changed(LIVE_FW, rules=[_changed(r, enable=0) for r in LIVE_FW['rules']])},
    'fw-off-in-spec': {'ct': _changed(CT, fw=_changed(CT['fw'], enable=0, rules=[])),
                       'fw': {'ct': {'enable': 0, 'policy_in': 'drop', 'policy_out': 'accept'}, 'rules': [],
                              'dc': {}, 'node': {'enable': 1}}},
    'plain-drift': {'plain_cfg': {'cores': 4, 'onboot': 1}},
}


@pytest.mark.parametrize('case', sorted(LXC_CASES))
def test_lxc_config_plan_and_left(case, frozen):
    targets, cfg_results, job_results, fw_results = _lxc_inputs(**LXC_CASES[case])
    variables = {'_lxc_targets': targets, '_lxc_cfg': {'results': cfg_results}, '_lxc_jobs': {'results': job_results},
                 '_lxc_fw': {'results': fw_results}, '_lxc_apply_keys': APPLY_KEYS, '_lxc_net_keys': NET_KEYS,
                 '_lxc_fw_rule_keys': RULE_KEYS}
    plan = pve.lxc_config_plan(targets, cfg_results, job_results, fw_results, APPLY_KEYS, NET_KEYS, RULE_KEYS)
    want = frozen(plan, 'plan')
    assert as_data(render(call_site('maintain_vm_hardware.yaml', '_lxc_plan', 'lxc_config_plan'), variables)) == want

    for apply in (False, True):
        want_left = frozen(pve.lxc_config_left(plan, apply), 'left, applied' if apply else 'left')
        assert as_data(render(call_site('maintain_vm_hardware.yaml', '_lxc_left', 'lxc_config_left'),
                              dict(variables, _lxc_plan=want, hw_apply=apply, ansible_check_mode=False))) == want_left


def test_lxc_config_plan_unit():
    targets, cfg_results, job_results, fw_results = _lxc_inputs(**LXC_CASES['spec-drift'])
    plan = pve.lxc_config_plan(targets, cfg_results, job_results, fw_results, APPLY_KEYS, NET_KEYS, RULE_KEYS)
    assert plan[0]['drift'] == [
        'cores: 2 -> 1', 'memory: 1024 -> 512', 'hostname: old -> bgw-syslog', 'rootfs: local-zfs 4G -> local-zfs 8G',
        'features: (unset) -> nesting=1',
        'net0.name: eth1 -> eth0', 'net0.bridge: vmbr1 -> vmbr0', 'net0.firewall: (unset) -> 1',
        'net0.hwaddr: BC:24:11:00:00:02 -> BC:24:11:00:00:01', 'net0.ip: dhcp -> 10.0.0.5/24',
        'net0.gw: (unset) -> 10.0.0.1',
    ]
    assert plan[0]['fix'] == {'cores': '1', 'memory': '512', 'hostname': 'bgw-syslog'}
    assert plan[1] == {'name': 'plain', 'host': 'plain', 'node': 'pve1', 'vmid': 951,
                       'base': 'https://cluster:8006/api2/json', 'auth': 'token-a',
                       'drift': ['onboot: (unset) -> True'], 'fix': {'onboot': 'True'}}
    left = pve.lxc_config_left(plan, True)
    assert left[0]['left'] == [d for d in plan[0]['drift'] if not d.startswith(('cores:', 'memory:', 'hostname:'))]
    assert pve.lxc_config_left(plan, False)[0]['left'] == plan[0]['drift']


def test_lxc_config_plan_empty():
    assert pve.lxc_config_plan([], [], [], [], APPLY_KEYS, NET_KEYS, RULE_KEYS) == []
    assert pve.lxc_config_left([], True) == []


# ── drift_alert_plan (alert on change, tasks/pve/drift_alerts.yaml) ────────────

PREFIX = '⚠️ Drift: '


def _cur(host, text):
    return {'name': host.split('.')[0], 'host': host, 'alert_text': text}


def _prev(host, status, fields):
    return {'hostname': host, 'status': status, 'fields': fields}


@pytest.mark.parametrize('current,previous,always,want', [
    # first run / lookup failed: no state, everything that drifts alerts
    ([_cur('a.lan', 'cores: 2 -> 4'), _cur('b.lan', '')], [], False, ['alert', 'ok']),
    ([_cur('a.lan', 'cores: 2 -> 4')], None, False, ['alert']),
    # new: the last run was success (an old alert with the same text does not count)
    ([_cur('a.lan', 'cores: 2 -> 4')], [_prev('a.lan', 'success', PREFIX + 'cores: 2 -> 4 | Fix: x')], False,
     ['alert']),
    # unchanged: recorded only
    ([_cur('a.lan', 'cores: 2 -> 4')], [_prev('a.lan', 'warning', PREFIX + 'cores: 2 -> 4 | Fix: x')], False,
     ['record']),
    ([_cur('a.lan', 'cores: 2 -> 4')], [_prev('a.lan', 'partial', PREFIX + 'cores: 2 -> 4')], False, ['record']),
    # the Fix text (running vs stopped) is not part of the comparison
    ([_cur('a.lan', 'cores: 2 -> 4')], [_prev('a.lan', 'warning', PREFIX + 'cores: 2 -> 4 | Fix: other')], False,
     ['record']),
    # changed: a line added, removed or different
    ([_cur('a.lan', 'cores: 2 -> 4\nscsi0: needs discard=on')],
     [_prev('a.lan', 'warning', PREFIX + 'cores: 2 -> 4 | Fix: x')], False, ['alert']),
    ([_cur('a.lan', 'cores: 2 -> 4')],
     [_prev('a.lan', 'warning', PREFIX + 'cores: 2 -> 4\nscsi0: needs discard=on | Fix: x')], False, ['alert']),
    ([_cur('a.lan', 'cores: 2 -> 6')], [_prev('a.lan', 'warning', PREFIX + 'cores: 2 -> 4 | Fix: x')], False,
     ['alert']),
    # warning row but its alert_log row is gone (pruned) or never written
    ([_cur('a.lan', 'cores: 2 -> 4')], [_prev('a.lan', 'warning', None)], False, ['alert']),
    # recovered / ok
    ([_cur('a.lan', '')], [_prev('a.lan', 'warning', PREFIX + 'x | Fix: y')], False, ['recovered']),
    ([_cur('a.lan', '')], [_prev('a.lan', 'success', None)], False, ['ok']),
    # another host's state is not used
    ([_cur('a.lan', 'cores: 2 -> 4')], [_prev('b.lan', 'warning', PREFIX + 'cores: 2 -> 4')], False, ['alert']),
    # always: unchanged drift is sent again; recovery and ok are unaffected
    ([_cur('a.lan', 'cores: 2 -> 4'), _cur('b.lan', '')],
     [_prev('a.lan', 'warning', PREFIX + 'cores: 2 -> 4 | Fix: x'), _prev('b.lan', 'warning', PREFIX + 'z')], True,
     ['alert', 'recovered']),
])
def test_drift_alert_plan_unit(current, previous, always, want):
    plan = pve.drift_alert_plan(current, previous, PREFIX, always)
    assert [p['action'] for p in plan] == want
    assert [{k: v for k, v in p.items() if k != 'action'} for p in plan] == current


def _yaml_tasks(path):
    out = []

    def walk(tasks):
        for t in tasks:
            out.append(t)
            walk(t.get('block', []))
            walk(t.get('rescue', []))
    walk(yaml.safe_load((ROOT / path).read_text()))
    return {t['name']: t for t in out if 'name' in t}


def _notify_stored_fields(fields):
    """alert_log.fields as tasks/common/notify.yaml writes it for these discord_fields (a warning adds nothing to them)."""
    task = _yaml_tasks('tasks/common/notify.yaml')['Record the alert in the logging DB']
    return render(task['ansible.mariadb.mariadb_query']['positional_args'][5], {'_notify_fields': fields})


def _da_fields(item):
    """The discord_fields tasks/pve/drift_alerts.yaml sends for one plan item."""
    block = _yaml_tasks('tasks/pve/drift_alerts.yaml')['Alert and record drift']
    return [{'name': f['name'], 'value': render(f['value'], {'_drift_item': item, '_da_fix': 'maintain ... FIX'})}
            for f in block['vars']['_da_fields']]


def _da_run(items, previous, mode='change', lines_key=None):
    variables = {'_da_items': items, '_da_prev': previous, 'vm_hw_alert': mode}
    if lines_key:
        variables['_da_lines_key'] = lines_key
    plan = as_data(render(call_site('tasks/pve/drift_alerts.yaml', '_da_plan', 'drift_alert_plan'), variables))
    return {p['name']: p for p in plan}


def _da_state(plan):
    """The state the next run reads: the maintenance status and the fields notify.yaml / the record task stored."""
    out = []
    for p in plan.values():
        stored = _notify_stored_fields(_da_fields(p)) if p['action'] in ('alert', 'record') else None
        out.append(_prev(p['host'], 'warning' if p['alert_text'] else 'success', stored))
    return out


def test_drift_alerts_round_trip_vm():
    """Runs of the real call site against the state the previous run left (alert_log text as notify.yaml writes it)."""
    left = pve.vm_hardware_left(_plan(), False, False, [], INVENTORY_ALL, pve.DISK_RE, DISK_FLAGS)
    drifting = sorted(p['name'] for p in left if p['left'])

    run1 = _da_run(left, [])                                    # first run: no state
    assert sorted(n for n, p in run1.items() if p['action'] == 'alert') == drifting
    assert {p['action'] for n, p in run1.items() if n not in drifting} == {'ok'}
    assert run1['apps']['alert_text'] == '\n'.join(run1['apps']['lines'])   # a real newline, as notify sent it

    run2 = _da_run(left, _da_state(run1))                       # unchanged: nothing is sent
    assert sorted(n for n, p in run2.items() if p['action'] == 'record') == drifting
    assert not [p for p in run2.values() if p['action'] == 'alert']
    assert sorted(n for n, p in _da_run(left, _da_state(run2), 'always').items()
                  if p['action'] == 'alert') == drifting      # -e vm_hw_alert=always

    assert drifting == ['apps', 'pbs', 'pdm', 'sandbox']
    changed = copy.deepcopy(left)                               # apps loses a line, pdm changes one, pbs is fixed
    for p in changed:
        if p['name'] == 'apps':
            p['lines'] = p['lines'][1:]
        if p['name'] == 'pdm':
            p['lines'] = ['cpu: host -> x86-64-v2-AES', 'sockets: 2 -> 1']
        if p['name'] == 'pbs':
            p['lines'], p['left'] = [], []
    run3 = _da_run(changed, _da_state(run2))
    assert {n: p['action'] for n, p in run3.items() if n in drifting} == {
        'apps': 'alert', 'pdm': 'alert', 'pbs': 'recovered', 'sandbox': 'record'}
    assert {p['action'] for n, p in run3.items() if n not in drifting} == {'ok'}
    run4 = _da_run(changed, _da_state(run3))                    # pbs stays fixed: no second recovery
    assert run4['pbs']['action'] == 'ok' and run4['apps']['action'] == 'record'


def test_drift_alerts_round_trip_lxc():
    targets, cfg, jobs, fw = _lxc_inputs(**LXC_CASES['spec-drift'])
    left = pve.lxc_config_left(pve.lxc_config_plan(targets, cfg, jobs, fw, APPLY_KEYS, NET_KEYS, RULE_KEYS), False)
    run1 = _da_run(left, [], lines_key='left')
    assert run1['bgw_syslog']['action'] == 'alert' and run1['bgw_syslog']['drift'] == left[0]['drift']
    run2 = _da_run(left, _da_state(run1), lines_key='left')
    assert run2['bgw_syslog']['action'] == 'record'
    fixed = [dict(p, left=[]) for p in left]
    assert _da_run(fixed, _da_state(run2), lines_key='left')['bgw_syslog']['action'] == 'recovered'


def test_drift_alerts_text_matches_the_alerts_sent_before():
    """alert_log rows written before alert-on-change hold the same drift text: no repeat on the first run after it."""
    left = pve.vm_hardware_left(_plan(), False, False, [], INVENTORY_ALL, pve.DISK_RE, DISK_FLAGS)
    plan = _da_run(left, [])
    # The old "⚠️ Drift" field value, double-quoted in YAML (so \n was a real newline)
    old = "{{ _hw_item.lines | join('\n') | truncate(1000) }}"
    for p in left:
        if p['left']:
            assert plan[p['name']]['alert_text'] == render(old, {'_hw_item': p})
    long_item = dict(left[0], name='long', host='long.lan', lines=['x' * 60] * 40, left=['cores'])
    assert _da_run([long_item], [])['long']['alert_text'] == render(old, {'_hw_item': long_item})


def test_drift_alerts_recovery_message():
    task = _yaml_tasks('tasks/pve/drift_alerts.yaml')['Report what recovered']
    plan = [dict(_cur('pbs.lan', ''), vmid=603, action='recovered'), dict(_cur('a.lan', 'x'), vmid=1, action='record'),
            dict(_cur('ct.lan', ''), vmid='950', action='recovered')]
    tpl = {'_da_recovered': task['vars']['_da_recovered']}
    variables = {'_da_plan': plan, '_da_kind': 'VM'}
    assert render(task['vars']['discord_detail'], variables, tpl) == '2 VM(s) match their definition again'
    assert render(task['vars']['discord_fields'][0]['value'], variables, tpl) == 'pbs.lan · VM 603\nct.lan · VM 950'
    assert render('{{ ' + task['when'] + ' }}', {'_da_plan': [plan[1]]}, tpl) is False


def test_drift_alerts_record_matches_notify():
    """The record-only row stores the same fields text as notify.yaml, so the next run compares like with like."""
    left = pve.vm_hardware_left(_plan(), False, False, [], INVENTORY_ALL, pve.DISK_RE, DISK_FLAGS)
    item = _da_run(left, [])['apps']
    fields = _da_fields(item)
    task = _yaml_tasks('tasks/pve/drift_alerts.yaml')['Record unchanged drift for Needs Attention (no Discord)']
    stored = render(task['ansible.mariadb.mariadb_query']['positional_args'][5], {'_da_fields': fields})
    assert stored == _notify_stored_fields(fields)
    assert stored.startswith(PREFIX + item['alert_text'] + ' | Fix: ')


# ── ha_resource_plan ────────────────────────────────────────────────────────────

HA_RESOURCES = [
    {'vmid': 602, 'name': 'pdm', 'state': 'started'},
    {'vmid': 400, 'name': 'core'},
    {'vmid': 401, 'name': 'apps', 'state': 'started', 'max_restart': 2, 'failback': True},
    {'vmid': 700, 'state': 'stopped', 'max_relocate': 1, 'auto-rebalance': 0},
]
HA_CURRENT = {
    'vm:602': {'sid': 'vm:602', 'state': 'started', 'max_restart': 1},
    'vm:400': {'sid': 'vm:400', 'state': 'stopped'},
    'vm:401': {'sid': 'vm:401', 'state': 'started', 'max_restart': '2', 'failback': 'True'},
    'vm:999': {'sid': 'vm:999', 'state': 'started'},
    'CT:120': {'sid': 'CT:120', 'state': 'started'},
    'ct:110': {'sid': 'ct:110', 'state': 'started'},
}


@pytest.mark.parametrize('resources,current', [
    (HA_RESOURCES, HA_CURRENT), ([], HA_CURRENT), (HA_RESOURCES, {}), ([], {}),
])
def test_ha_resource_plan(resources, current, frozen):
    frozen(pve.ha_resource_plan(resources, current))


def test_ha_resource_plan_real_definitions(repo_vars):
    current = {'vm:%s' % r['vmid']: {'sid': 'vm:%s' % r['vmid'], 'state': r['state']} for r in repo_vars['ha_resources']}
    plan = pve.ha_resource_plan(repo_vars['ha_resources'], current)
    assert {p['action'] for p in plan} == {'ok'}


def test_ha_resource_plan_unit():
    plan = pve.ha_resource_plan(HA_RESOURCES, HA_CURRENT)
    assert [(p['sid'], p['action']) for p in plan] == [
        ('vm:602', 'ok'), ('vm:400', 'set'), ('vm:401', 'ok'), ('vm:700', 'create'),
        ('ct:110', 'delete'), ('CT:120', 'delete'), ('vm:999', 'delete')]
    assert plan[1]['changes'] == {'state': 'started'}
    assert plan[3]['changes'] == {'state': 'stopped', 'max_relocate': 1, 'auto-rebalance': 0}


HA_OPTIONS = {'ha': {'shutdown_policy': 'migrate'}, 'crs': {'ha': 'static', 'ha-auto-rebalance': 1}}


def _ha_reads(resources, options=None, guests=(400, 401, 602, 700)):
    """The live HA state as `pvesh get` returns it."""
    return {'resources': resources, 'guests': [{'vmid': v, 'name': 'vm%d' % v} for v in guests],
            'options': options or {'ha': {'shutdown_policy': 'migrate'}, 'crs': {'ha': 'static', 'ha-auto-rebalance': 1}}}


def test_pve_ha_plan_in_sync(repo_vars):
    live = [{'sid': 'vm:%s' % r['vmid'], 'state': r['state']} for r in repo_vars['ha_resources']]
    options = {'ha': repo_vars['ha_options'], 'crs': repo_vars['ha_crs']}
    reads = _ha_reads(live, options, [r['vmid'] for r in repo_vars['ha_resources']])
    assert pve.pve_ha_plan(repo_vars['ha_resources'], reads, options) == {
        'in_sync': True, 'findings': [], 'actions': []}


def test_pve_ha_plan_says_what_differs_and_how_to_fix_it():
    reads = _ha_reads([{'sid': 'vm:400', 'state': 'stopped'}, {'sid': 'vm:602', 'state': 'started'}],
                      {'ha': {}, 'crs': {'ha': 'basic', 'ha-rebalance-on-start': 1}})
    wanted = [{'vmid': 400, 'name': 'core'}, {'vmid': 700, 'name': 'amp', 'max_restart': 2}]
    plan = pve.pve_ha_plan(wanted, reads, HA_OPTIONS)
    assert plan['findings'] == [
        'core (vm:400): state stopped (want state started)',
        'amp (vm:700): not under HA (want state started, max_restart 2)',
        'vm602 (vm:602): under HA, but without an ha block in hosts.yaml (removed only with ha_prune=true)',
        'cluster option ha: shutdown_policy not set (want shutdown_policy migrate)',
        'cluster option crs: ha basic, ha-auto-rebalance not set (want ha static, ha-auto-rebalance 1)']
    assert [a['argv'][1:] for a in plan['actions']] == [
        ['set', '/cluster/ha/resources/vm:400', '--state', 'started'],
        ['create', '/cluster/ha/resources', '--sid', 'vm:700', '--state', 'started', '--max_restart', '2'],
        ['set', '/cluster/options', '--ha', 'shutdown_policy=migrate'],
        # a live key that is not in the definitions is written back: pvesh replaces the whole option
        ['set', '/cluster/options', '--crs', 'ha=static,ha-rebalance-on-start=1,ha-auto-rebalance=1']]


def test_pve_ha_plan_removes_only_with_prune():
    reads = _ha_reads([{'sid': 'vm:602', 'state': 'started'}])
    assert pve.pve_ha_plan([], reads, HA_OPTIONS)['actions'] == []
    pruned = pve.pve_ha_plan([], reads, HA_OPTIONS, prune=True)
    assert [a['argv'] for a in pruned['actions']] == [['pvesh', 'delete', '/cluster/ha/resources/vm:602']]
    assert not pruned['in_sync']


def test_pve_ha_plan_reports_a_defined_guest_that_does_not_exist():
    plan = pve.pve_ha_plan([{'vmid': 999, 'name': 'gone'}], _ha_reads([]), HA_OPTIONS)
    assert plan['findings'] == ['gone (vm:999): has an ha block in hosts.yaml, but the cluster has no such guest']
    assert plan['actions'] == [] and not plan['in_sync']


# ── maintain_pve.yaml: resource pool sync ───────────────────────────────────────

POOL_VARS = {'pve_pool_hosted_vmid_min': 800, 'pve_pool_hosted_vmid_max': 899, 'pve_pool_public_hosted_vlan': 1682,
             'pve_pool_test_vlan': 1683, 'pve_pool_exclude_vmids': [200, '201', 202]}


def _cfg(vmid, net0=None, failed=False, **extra):
    """One registered "Get config for each QEMU VM" loop result."""
    r = {'failed': failed, 'changed': False, 'item': {'vmid': vmid, 'name': 'vm%s' % vmid, 'node': 'pve1'}}
    if net0 is not None:
        r['json'] = {'data': {'net0': net0, 'cores': 2}}
    r.update(extra)
    return r


VM_CONFIGS = [
    _cfg(100, 'virtio=BC:24:11:00:00:01,bridge=vmbr0,firewall=1'),
    _cfg(400, 'virtio=BC:24:11:00:00:02,bridge=vmbr0'),
    _cfg('401', 'virtio=BC:24:11:00:00:03,bridge=vmbr0'),                     # vmid as a string
    _cfg(200, 'virtio=BC:24:11:00:00:04,bridge=vmbr0'),                       # excluded
    _cfg(201, 'virtio=BC:24:11:00:00:05,bridge=vmbr0'),                       # excluded (as '201')
    _cfg(799, 'virtio=BC:24:11:00:00:06,bridge=vmbr0'),
    _cfg(800, 'virtio=BC:24:11:00:00:07,bridge=vmbr0'),
    _cfg(850, 'virtio=BC:24:11:00:00:08,bridge=vmbr0'),
    _cfg(899, 'virtio=BC:24:11:00:00:09,bridge=vmbr0'),
    _cfg(900, 'virtio=BC:24:11:00:00:0a,bridge=vmbr0'),
    _cfg(810, 'virtio=BC:24:11:00:00:0b,bridge=vmbr0,tag=1682'),
    _cfg(811, 'virtio=BC:24:11:00:00:0c,bridge=vmbr0,tag=1682,firewall=1'),
    _cfg(812, 'virtio=BC:24:11:00:00:0d,bridge=vmbr0,tag=16820'),             # another tag, not 1682
    _cfg(910, 'virtio=BC:24:11:00:00:0e,bridge=vmbr0,tag=1683'),
    _cfg(911, 'tag=1683,virtio=BC:24:11:00:00:0f,bridge=vmbr0'),
    _cfg(300, 'virtio=BC:24:11:00:00:10,bridge=vmbr0,tag=50'),                # tagged, no pool
    _cfg(301, 'virtio=BC:24:11:00:00:11,bridge=vmbr0,mtag=5'),                # not a tag option: untagged
    _cfg(302, failed=True, msg='HTTP Error 500'),                             # config read failed
    _cfg(303, failed=1, json={'data': {'net0': 'virtio=x,bridge=vmbr0'}}),
    _cfg(304, failed='yes', json={'data': {'net0': 'virtio=x,bridge=vmbr0'}}),  # 'yes' != true: kept
    _cfg(305, json={'data': {'cores': 1}}),                                   # no net0
    _cfg(306, json={'data': {'net0': None}}),                                 # net0 null: untagged
    _cfg(307, json=None),
    _cfg(308, json={'data': None}),
    _cfg(400, 'virtio=BC:24:11:00:00:12,bridge=vmbr0'),                       # same VMID twice
    _cfg(810, 'virtio=BC:24:11:00:00:13,bridge=vmbr0,tag=1682'),
]

POOL_CASES = {
    'typical': VM_CONFIGS,
    'empty': [],
    'all-failed': [_cfg(1, failed=True), _cfg(2, failed=True)],
    'only-tagged': [_cfg(5, 'virtio=x,tag=1683'), _cfg(6, 'virtio=x,tag=1682')],
}


def _pool(*members, raw=True):
    """A registered GET /pools/<id> result (raw uri register or _pve_api_result: same shape)."""
    data = {'poolid': 'p', 'comment': ''}
    if members:
        data['members'] = list(members)
    return {'status': 200, 'changed': False, 'failed': False, 'json': {'data': data}}


def _m(vmid, kind='qemu'):
    return {'id': '%s/%s' % (kind, vmid), 'vmid': vmid, 'type': kind, 'node': 'pve1', 'name': 'vm%s' % vmid}


POOL_MEMBER_CASES = {
    'typical': {'_production_pool': _pool(_m(100), _m('400'), _m(401, 'lxc'), _m(555),
                                          {'id': 'storage/pve1/local', 'type': 'storage', 'storage': 'local'}),
                '_hosted_pool': _pool(_m(800), _m(850)),
                '_public_hosted_pool': _pool(),                                # no members key
                '_test_pool': _pool(_m(910), _m(911), _m(810))},
    'all-empty': {'_production_pool': _pool(), '_hosted_pool': _pool(), '_public_hosted_pool': _pool(),
                  '_test_pool': _pool()},
    'odd-results': {'_production_pool': {'json': {'data': None}}, '_hosted_pool': {'json': {}},
                    '_public_hosted_pool': {'status': -1, 'failed': False}, '_test_pool': _pool(_m(5))},
}


@pytest.mark.parametrize('members', sorted(POOL_MEMBER_CASES))
@pytest.mark.parametrize('case', sorted(POOL_CASES))
def test_pve_pool_vmids_and_new(case, members, frozen):
    variables = dict(POOL_VARS, _vm_configs={'results': copy.deepcopy(POOL_CASES[case])},
                     **copy.deepcopy(POOL_MEMBER_CASES[members]))
    site = render(call_site('tasks/pve/pve_pool_sync.yaml', '_pool_vmids', 'pve_pool_vmids'), variables)
    direct = pve.pve_pool_vmids(variables['_vm_configs']['results'], POOL_VARS['pve_pool_exclude_vmids'], 800, 899,
                                1682, 1683)
    assert site == direct and set(site) == set(pve.POOLS)
    frozen(direct, 'vmids')
    variables['_pool_vmids'] = site
    variables['_pool_members'] = {'results': [dict(variables['_%s_pool' % p], item={'key': p, 'poolid': p})
                                              for p in pve.POOLS]}
    new_site = render(call_site('tasks/pve/pve_pool_sync.yaml', '_pool_new_vmids', 'pve_pool_new_vmids'), variables)
    new = pve.pve_pool_new_vmids(site, {p: variables['_%s_pool' % p] for p in pve.POOLS})
    assert new_site == new
    frozen(new, 'new')


def test_pve_pool_vmids_real_config(repo_vars):
    """The repo's real pool settings (pve_platform.yaml); the test VLAN is a reference there, so its value is given."""
    variables = {k: v for k, v in repo_vars.items() if k.startswith('pve_pool_')}
    variables.update(pve_pool_test_vlan=1683, _vm_configs={'results': copy.deepcopy(VM_CONFIGS)},
                     **copy.deepcopy(POOL_MEMBER_CASES['typical']))
    site = render(call_site('tasks/pve/pve_pool_sync.yaml', '_pool_vmids', 'pve_pool_vmids'), variables)
    assert site['production'] and site['test'] == [910, 911]
    assert not set(site['production']) & set(variables['pve_pool_exclude_vmids'])


def test_pve_pool_vmids_unit():
    got = pve.pve_pool_vmids(VM_CONFIGS, [200, '201', 202], 800, 899, 1682, 1683)
    assert got == {'production': [100, 301, 304, 306, 400, 401, 799, 900], 'hosted': [800, 850, 899],
                   'public_hosted': [810, 810, 811], 'test': [910, 911]}
    assert pve.pve_pool_vmids([], [], 800, 899, 1682, 1683) == {p: [] for p in pve.POOLS}


def test_pve_pool_vmids_missing_failed_is_an_error():
    bad = [{'item': {'vmid': 1}, 'json': {'data': {'net0': 'virtio=x'}}}]
    with pytest.raises(KeyError):
        pve.pve_pool_vmids(bad, [], 800, 899, 1682, 1683)


def test_pve_pool_new_vmids_unit():
    wanted = {'production': [100, 400, 401], 'hosted': [800], 'public_hosted': [810], 'test': []}
    pools = POOL_MEMBER_CASES['typical']
    got = pve.pve_pool_new_vmids(wanted, {p: pools['_%s_pool' % p] for p in pve.POOLS})
    # 401 is in production only as an LXC, so it is still added; '400' (string vmid) counts as a member
    assert got == {'production': [401], 'hosted': [], 'public_hosted': [810], 'test': []}


# ── helpers ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('value,want', [
    (True, True), (False, False), ('yes', True), ('No', False), ('on', True), ('1', True), (1, True), (0, False),
    ('true', True), ('TRUE', True), ('maybe', False), (None, False), (1.0, True), ([], False),
])
def test_to_bool_matches_ansible(value, want):
    assert pve._to_bool(value) is want
    if not isinstance(value, list):
        assert render('{{ v | bool }}', {'v': value}) is want


@pytest.mark.parametrize('value', ['8', 8, '8.7', 8.7, '', None, 'x', True])
def test_to_int_matches_jinja(value):
    assert pve._to_int(value) == render('{{ v | int }}', {'v': value})


@pytest.mark.parametrize('items', [['scsi0', 'SCSI0', 'cores', 'scsi0'], ['a', 'A', 'b'], [1, 2, 1], []])
def test_unique_matches_jinja(items):
    assert pve._unique(items) == render('{{ x | unique }}', {'x': items})


def test_sort_key_matches_jinja():
    keys = ['vm:200', 'CT:120', 'ct:110', 'Vm:100']
    assert sorted(keys, key=pve._jinja_sort_key) == render('{{ x | sort }}', {'x': keys})

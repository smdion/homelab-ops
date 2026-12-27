"""filter_plugins/monitoring.py: equivalence with the original Jinja (tasks/monitoring/inventory_coverage.yaml,
tasks/monitoring/beszel_desired.yaml) and direct unit tests.

Each equivalence case renders the ORIGINAL program (original_jinja.py, verbatim), the CURRENT call site (read from
the YAML) and a direct call of the filter on the same inputs, and asserts they are equal. The real definitions of
this repo are one of the inputs.
"""

import copy

import monitoring
import original_jinja as orig
import pytest
import yaml
from conftest import ROOT, as_data, call_site, inventory_from_definitions, render

# ── inventory_coverage ──────────────────────────────────────────────────────────

VM_DEFINITIONS = {
    'core': {'vm_id': 400, 'inventory_groups': ['core', 'ubuntu', 'docker_stacks']},
    'apps': {'vm_id': 401, 'inventory_groups': ['apps', 'ubuntu']},                 # not in apps
    'sandbox': {'vm_id': 900, 'inventory_groups': ['ubuntu', 'on_demand'], 'parked': 'yes'},
    'desktop': {'vm_id': 500, 'unmanaged': 'never built'},
    'freshjams': {'vm_id': 1212, 'unmanaged': 'hand-built'},                         # but in the inventory
    'blank': {'vm_id': 501, 'unmanaged': '   '},
    'both': {'vm_id': 502, 'inventory_groups': ['ubuntu'], 'unmanaged': 'x'},
    'neither': {'vm_id': 503},
    'stringy': {'vm_id': 504, 'inventory_groups': 'ubuntu'},
    'empty': {'vm_id': 505, 'inventory_groups': []},
    'ghost': {'vm_id': 506, 'inventory_groups': ['no_such_group']},
    'idle': {'vm_id': 507, 'inventory_groups': ['ubuntu'], 'parked': True},          # parked + in on_demand group
    'Mixed': {'vm_id': 508},                                                          # same finding text, other case
    'mixed': {'vm_id': 509},
    'template': {'vm_template': True},                                                # no vm_id: not checked
    'derived': 'not a mapping',
}
HOST_DEFINITIONS = {
    'bgw_syslog': {'vm_hostname': 'bgw-syslog.lan', 'inventory_groups': ['debian', 'on_demand']},
    'pdm': {'vm_hostname': 'pdm.lan'},
    'nas': {'vm_hostname': '', 'inventory_groups': ['nas_group']},                    # empty hostname: the key
    'odd': None,
}
GROUPS = {
    'all': ['core.lan', 'apps.lan', 'sandbox.lan', 'freshjams.lan', 'both', 'idle.lan', 'bgw-syslog.lan', 'pdm.lan',
            'leftover.lan', 'old-runner'],
    'core': ['core.lan'], 'apps': [], 'ubuntu': ['core.lan', 'apps.lan', 'sandbox.lan', 'both', 'idle.lan', 'leftover.lan'],
    'docker_stacks': ['core.lan'], 'on_demand': ['sandbox.lan', 'bgw-syslog.lan', 'idle.lan'],
    'debian': ['bgw-syslog.lan', 'pdm.lan'], 'ledgr_runners': ['old-runner'], 'nas_group': ['nas.lan'],
}

COVERAGE_CASES = {
    'full': {},
    'one-vm': {'_ic_names': ['apps']},
    'host-entry': {'_ic_names': ['bgw_syslog', 'core']},
    'unknown-name': {'_ic_names': ['nope']},
    'custom-reverse': {'_ic_reverse_groups': ['debian', 'missing_group']},
    'no-reverse-groups': {'_ic_reverse_groups': []},
}


def _coverage_vars(case, vm=None, hosts=None, groups=None):
    out = {'vm_definitions': VM_DEFINITIONS if vm is None else vm, 'groups': GROUPS if groups is None else groups}
    if hosts is not False:
        out['host_definitions'] = HOST_DEFINITIONS if hosts is None else hosts
    out.update(COVERAGE_CASES[case])
    return out


def _coverage_check(variables):
    """Original (then the unpack task) vs the current two tasks vs the filter."""
    raw = render(orig.INV_COVERAGE, variables)
    want = as_data(raw)
    current = as_data(render(call_site('tasks/monitoring/inventory_coverage.yaml', '_inv_coverage',
                                       'inventory_coverage'), variables))
    assert current == want
    got = monitoring.inventory_coverage(variables['vm_definitions'], variables.get('host_definitions', {}),
                                        variables['groups'], variables.get('_ic_names', []),
                                        variables.get('_ic_reverse_groups'))
    assert as_data(got) == want
    return want


@pytest.mark.parametrize('case', sorted(COVERAGE_CASES))
def test_inventory_coverage_matches_original(case):
    _coverage_check(_coverage_vars(case))


def test_inventory_coverage_without_host_definitions():
    _coverage_check(_coverage_vars('full', hosts=False))


def test_inventory_coverage_empty():
    want = _coverage_check(_coverage_vars('full', vm={}, hosts={}, groups={'all': []}))
    assert want == {'findings': [], 'checked': 0}


def test_inventory_coverage_real_definitions(repo_vars):
    vm, hosts = repo_vars['vm_definitions'], repo_vars['host_definitions']
    groups = inventory_from_definitions(vm, hosts)
    groups['ubuntu'].append('retired-vm.lan')
    want = _coverage_check({'vm_definitions': vm, 'host_definitions': hosts, 'groups': groups})
    assert 'retired-vm: in inventory group ubuntu but has no vm_definitions or host_definitions entry' in want['findings']
    assert want['checked'] > 5


def test_inventory_coverage_unit():
    got = monitoring.inventory_coverage(VM_DEFINITIONS, HOST_DEFINITIONS, GROUPS)
    findings = got['findings']
    assert got['checked'] == 16
    assert 'apps: not in inventory group apps' in findings
    assert 'freshjams: marked unmanaged (hand-built) but it is in the inventory' in findings
    assert 'blank: unmanaged needs a reason' in findings
    assert 'both: has both inventory_groups and unmanaged (pick one)' in findings
    assert 'stringy: inventory_groups must be a non-empty list' in findings
    assert 'ghost: inventory group no_such_group does not exist' in findings
    assert any(f.startswith('sandbox: both parked and on_demand') for f in findings)
    assert any(f.startswith('idle: both parked and on_demand') for f in findings)
    assert 'leftover: in inventory group ubuntu but has no vm_definitions or host_definitions entry' in findings
    assert 'nas: not in inventory group nas_group' not in findings
    # Jinja's unique is case-insensitive: the 'mixed' finding folds into the 'Mixed' one
    assert [f for f in findings if f.lower().startswith('mixed:')] == [
        'Mixed: no inventory_groups and no unmanaged reason in vm_definitions']


# ── beszel_desired ──────────────────────────────────────────────────────────────

ALERT_DEFAULTS = {'Status': {'value': 0, 'min': 5}, 'CPU': {'value': 95, 'min': 30},
                  'Memory': {'value': 90, 'min': 10}, 'Disk': {'value': 85, 'min': 10}}
BESZEL_VMS = {
    'core': {'vm_hostname': 'core.lan', 'vm_ip': '10.0.0.40', 'beszel': {'agent': 'container'},
             'guacamole': {'name': 'Core', 'group': 'Docker'}},
    'amp': {'vm_hostname': 'amp.lan', 'vm_ip': '', 'beszel': {'agent': 'binary', 'name': '', 'alerts': {'CPU': 80}},
            'proxy': [{'subdomain': 'amp'}, {'subdomain': 'amp2', 'upstream_ip': '10.0.0.70'}]},
    'runner': {'vm_hostname': 'runner.lan', 'vm_ip': '10.0.0.41',
               'beszel': {'agent': 'binary', 'name': 'Runner', 'alerts': {'CPU': False, 'Disk': 70, 'Memory': 0}}},
    'sandbox': {'vm_hostname': 'sandbox.lan', 'beszel': {'agent': 'binary', 'parked': True, 'address': '10.0.0.90'}},
    'desktop': {'vm_hostname': 'desktop.lan', 'beszel': {'agent': 'none', 'reason': 'often off'}},
    'nobeszel': {'vm_hostname': 'nobeszel.lan'},
    'parked': {'vm_hostname': '', 'vm_ip': '10.0.0.91', 'parked': 'no', 'beszel': {'agent': 'binary', 'parked': True},
               'guacamole': None},
    'derived': 'not a mapping',
}
BESZEL_HOSTS = {
    'vps': {'vm_hostname': 'vps.remote', 'beszel': {'agent': 'binary', 'alerts': {'NetworkMonitorLoss': False}},
            'proxy': {'upstream_ip': '10.8.0.1'}},
    'apps_host': {'vm_hostname': 'apps.lan', 'beszel': {'agent': 'container'}, 'proxy': {'subdomain': 'x'}},
    'bgw_syslog': {'vm_hostname': 'bgw-syslog.lan', 'beszel': {'agent': 'binary'}, 'vm_ip': 10},
    'nas': {'vm_hostname': 'nas.lan'},
}
MONITORS = {
    'vps': [{'protocol': 'http', 'target': 'https://auth.internal/health'}],
    'apps_host': [{'protocol': 'tcp', 'target': '10.0.0.41', 'port': '5432', 'interval': '30'},
                  {'protocol': 'http', 'target': 'https://www.internal/'}],
}

BESZEL_CASES = {
    'typical': {},
    'no-monitors-var': {'drop': ['beszel_network_monitors']},
    'defaults': {'drop': ['beszel_network_monitor_interval', 'beszel_network_monitor_loss']},
    'no-on-demand-group': {'groups': {'all': []}},
    'empty': {'vm_definitions': {}, 'host_definitions': {}},
}


def _beszel_vars(case):
    spec = BESZEL_CASES[case]
    out = {'vm_definitions': BESZEL_VMS, 'host_definitions': BESZEL_HOSTS,
           'groups': {'all': [], 'on_demand': ['runner.lan', 'bgw-syslog']}, 'beszel_alert_defaults': ALERT_DEFAULTS,
           'beszel_network_monitors': MONITORS, 'beszel_agent_port': 45876, 'beszel_network_monitor_interval': 120,
           'beszel_network_monitor_loss': {'value': 10, 'min': 0}}
    out.update({k: v for k, v in spec.items() if k != 'drop'})
    for k in spec.get('drop', []):
        out.pop(k)
    return out


def _beszel_check(variables):
    want = render(orig.BESZEL_DESIRED, variables)
    current = render(call_site('tasks/monitoring/beszel_desired.yaml', '_beszel_desired', 'beszel_desired'), variables)
    assert isinstance(want, str) and isinstance(current, str)
    assert current == want                         # the fact is the same JSON text, byte for byte
    got = monitoring.beszel_desired(
        variables['vm_definitions'], variables['host_definitions'], variables['groups'].get('on_demand', []),
        variables['beszel_alert_defaults'], variables.get('beszel_network_monitors', {}),
        variables['beszel_agent_port'], variables.get('beszel_network_monitor_interval', 60),
        variables.get('beszel_network_monitor_loss'))
    assert as_data(got) == as_data(want)
    return as_data(want)


@pytest.mark.parametrize('case', sorted(BESZEL_CASES))
def test_beszel_desired_matches_original(case):
    _beszel_check(_beszel_vars(case))


def test_beszel_desired_real_definitions(repo_vars):
    variables = {k: repo_vars[k] for k in ('vm_definitions', 'host_definitions', 'beszel_alert_defaults',
                                           'beszel_network_monitors', 'beszel_agent_port',
                                           'beszel_network_monitor_interval', 'beszel_network_monitor_loss')}
    groups = inventory_from_definitions(repo_vars['vm_definitions'], repo_vars['host_definitions'])
    variables['groups'] = groups
    want = _beszel_check(variables)
    assert len(want) > 5


def test_beszel_desired_unit():
    got = {s['key']: s for s in monitoring.beszel_desired(BESZEL_VMS, BESZEL_HOSTS, ['runner.lan', 'bgw-syslog'],
                                                          ALERT_DEFAULTS, MONITORS, 45876)}
    assert list(got) == ['core', 'amp', 'runner', 'sandbox', 'parked', 'vps', 'apps_host', 'bgw_syslog']
    assert got['core']['name'] == 'Core' and got['core']['address'] == '10.0.0.40' and not got['core']['parked']
    assert got['amp']['name'] == 'amp' and got['amp']['address'] == '10.0.0.70'
    assert got['amp']['alerts']['CPU'] == {'value': 80, 'min': 30}
    assert got['runner']['parked'] and got['runner']['alerts']['Status'] is False
    assert got['runner']['alerts']['CPU'] is False and got['runner']['alerts']['Disk'] == {'value': 70, 'min': 10}
    assert got['runner']['alerts']['Memory'] == {'value': 0, 'min': 10}      # 0 is a threshold, not false
    assert got['sandbox']['parked'] and got['sandbox']['address'] == '10.0.0.90'
    # top-level parked: 'no' wins over beszel.parked
    assert got['parked']['parked'] is False and got['parked']['short'] == 'parked' and got['parked']['name'] == 'parked'
    assert got['vps']['address'] == '10.8.0.1' and 'NetworkMonitorLoss' not in got['vps']['alerts']
    assert got['apps_host']['alerts']['NetworkMonitorLoss'] == {'value': 5, 'min': 0}
    assert got['apps_host']['monitors'] == [
        {'protocol': 'tcp', 'target': '10.0.0.41', 'port': 5432, 'interval': 30},
        {'protocol': 'http', 'target': 'https://www.internal/', 'port': 0, 'interval': 60}]
    assert got['bgw_syslog']['parked'] and got['bgw_syslog']['address'] == '10'


def test_beszel_host_probes():
    monitors = {'vps': [{'protocol': 'http', 'target': 'https://auth/', 'hosts': ['apps', 'core']}],
                'core': [{'protocol': 'tcp', 'target': '10.0.0.41', 'port': '2525', 'hosts': ['apps']},
                         {'protocol': 'icmp', 'target': '1.1.1.1'}],
                'gone': [{'protocol': 'icmp', 'target': '10.0.0.41', 'hosts': ['apps']}]}      # not a Beszel system
    desired = [{'key': 'vps', 'address': '10.8.0.1'}, {'key': 'core', 'address': '10.0.0.40'}]
    auth = {'address': '10.8.0.1', 'protocol': 'http', 'target': 'https://auth/', 'port': 0}
    assert monitoring.beszel_host_probes(monitors, desired, 'core') == [auth]
    assert monitoring.beszel_host_probes(monitors, desired, 'apps') == [
        auth, {'address': '10.0.0.40', 'protocol': 'tcp', 'target': '10.0.0.41', 'port': 2525}]
    assert monitoring.beszel_host_probes(monitors, desired, '') == []
    assert monitoring.beszel_host_probes(None, desired, 'core') == []


def test_beszel_probe_hosts_are_definitions():
    """A typo in `hosts` would silently leave the probe running during that host's planned work."""
    monitors = yaml.safe_load((ROOT / 'vars/configs/beszel.yaml').read_text())['beszel_network_monitors']
    named = {h for probes in monitors.values() for m in probes for h in m.get('hosts', [])}
    assert named and named <= set(monitors)


def test_beszel_desired_does_not_mutate_inputs():
    before = copy.deepcopy((BESZEL_VMS, BESZEL_HOSTS, ALERT_DEFAULTS, MONITORS))
    monitoring.beszel_desired(BESZEL_VMS, BESZEL_HOSTS, [], ALERT_DEFAULTS, MONITORS, 1)
    assert (BESZEL_VMS, BESZEL_HOSTS, ALERT_DEFAULTS, MONITORS) == before


@pytest.mark.parametrize('items', [['a', 'A', 'b', 'a'], ['Admins', 'admins', 'Ops'], [1, '1', True, 2], []])
def test_unique_matches_jinja(items):
    assert monitoring._unique(items) == render('{{ x | unique }}', {'x': items})

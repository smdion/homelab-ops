"""filter_plugins/definitions_views.py + filter_plugins/definitions.py: the host model v2 (plan PR 4, PR 5, PR 6).

vars/definitions/hosts.yaml and the stack files (vars/definitions/stacks/) are the source; every list a play reads is made
from them. The repo check (scripts/check_definitions.py) must pass on the real files: schema, stack files that fit
together, the derived-view rules, and the Jinja views agreeing with the Python ones. Small inputs test the rules.
"""

import copy
import importlib.util
import json

import definitions as gen
import definitions_views as dv
import jsonschema
import pytest
import yaml
from conftest import ROOT


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


check = _load('check_definitions', 'scripts/check_definitions.py')
show = _load('show_definitions', 'scripts/show_definitions.py')
SCHEMA = json.loads((ROOT / 'scripts' / 'schemas' / 'host_model_v2.schema.json').read_text())


def test_a_guacamole_entry_needs_a_known_group_and_its_own_name():
    good = [('core', {'name': 'Core', 'group': 'SSH'}), ('screen', {'name': 'Core', 'group': 'Desktops'})]
    assert check.guacamole_problems(good, ['SSH', 'Desktops']) == []
    problems = check.guacamole_problems([*good, ('new', {'name': 'New', 'group': 'Docker'}),
                                         ('other', {'name': 'Core', 'group': 'SSH'})], ['SSH', 'Desktops'])
    assert len(problems) == 2
    assert "new is in group 'Docker'" in problems[0]
    assert "core and other are both named 'Core' in SSH" in problems[1]


@pytest.fixture(scope='module')
def model():
    return gen.load_model(ROOT)


def test_repo_check_passes():
    problems, n = check.run(ROOT)
    assert problems == [], '\n'.join(problems)
    assert n > 20


def test_every_host_is_in_one_of_the_two_lists(model):
    defs = gen.load()
    vms, hosts = set(defs['vm_definitions']), set(defs['host_definitions'])
    assert not vms & hosts and vms | hosts == set(model['hosts'])


def test_no_group_vars_file_sets_a_list_again():
    """A file of group_vars/all would win over the inventory plugin without a word."""
    for path in (ROOT / 'group_vars').rglob('*.yaml'):
        again = set(yaml.safe_load(path.read_text()) or {}) & set(gen.NAMES)
        assert not again, '%s sets %s' % (path.name, again)


def test_show_definitions_prints_one_entry(capsys):
    assert show.main(['vip_definitions', 'core']) == 0
    assert yaml.safe_load(capsys.readouterr().out) == {'vip_definitions': {'core': gen.load()['vip_definitions']['core']}}
    assert show.main(['vip_definitions', 'nobody']) == 1


# ── stack files (vars/definitions/stacks/) ───────────────────────────────────────────────────────────────────────

STACK_HOSTS = {'vm': {'docker_stacks': {'stacks': ['web', 'data']}}, 'nas': {'unraid_host': {'stacks': ['media']}}}


def _stack_files():
    return {
        'data': {'stack': {'description': 'd'}, 'containers': {'db': {'image': 'i'}},
                 'apps': {'log': {'stack': 'none', 'db_names': ['log']}}},
        'loose': {'containers': {'tool': {'image': 't'}}},
        'media': {'stack': {'description': 'm'}, 'containers': {'player': {'image': 'p'}},
                  'apps': {'player': {'containers': ['player']}}},
        'web': {'stack': {'description': 'w'}, 'containers': {'site': {'image': 's'}}, 'apps': {'site': {'db_names': ['s']}}},
    }


def test_stack_files_become_the_catalogs_by_the_machine_that_runs_them():
    out = gen.join_stacks(_stack_files(), STACK_HOSTS)
    assert out == {
        'stack_definitions': {'data': {'description': 'd'}, 'web': {'description': 'w'}},
        'container_definitions': {'db': {'stack': 'data', 'image': 'i'}, 'tool': {'image': 't'},
                                  'site': {'stack': 'web', 'image': 's'}},
        'app_definitions': {'log': {'db_names': ['log']}, 'player': {'containers': ['player']},
                            'site': {'stack': 'web', 'db_names': ['s']}},
        'unraid_stack_definitions': {'media': {'description': 'm'}},
        'unraid_container_definitions': {'player': {'stack': 'media', 'image': 'p'}},
    }
    # the move to Compose on unRAID: only the machine's block changes
    moved = gen.join_stacks(_stack_files(), {**STACK_HOSTS, 'nas': {'docker_stacks': {'stacks': ['media']}}})
    assert moved['container_definitions']['player'] == {'stack': 'media', 'image': 'p'}
    assert not moved['unraid_container_definitions'] and moved['app_definitions']['player']['stack'] == 'media'


@pytest.mark.parametrize('change, expected', [
    (lambda f: f.pop('web'), 'web: in hosts.yaml, but vars/definitions/stacks/web.yaml does not define it'),
    (lambda f: f.update(old={'stack': {}, 'containers': {}}), 'old: no machine runs it in hosts.yaml'),
    (lambda f: f['web'].update(container={}), 'web: unknown key container'),
    (lambda f: f['web']['containers'].update(player={}), 'web: player is also in media'),
    (lambda f: f['web']['apps'].update(log={}), 'web: log is also in data'),
    (lambda f: f['web']['containers']['site'].update(stack='web'), 'web: site has a stack: of its own'),
    (lambda f: f['web']['apps']['site'].update(stack='data'), 'web: site has a stack: of its own'),
])
def test_stack_files_that_do_not_fit_are_refused(change, expected):
    files = _stack_files()
    change(files)
    with pytest.raises(ValueError, match='stack files:') as e:
        gen.join_stacks(files, STACK_HOSTS)
    assert expected in str(e.value)


def test_a_stack_is_compose_or_unraid_not_both():
    hosts = {**STACK_HOSTS, 'nas': {'unraid_host': {'stacks': ['media', 'web']}}}
    with pytest.raises(ValueError, match='web: both a Compose and an unRAID stack in hosts.yaml'):
        gen.join_stacks(_stack_files(), hosts)


def test_d9_no_guacamole_in_pve_definitions():
    defs = gen.load()
    pve, hosts = defs['pve_definitions'], defs['host_definitions']
    assert pve and all('guacamole' not in node for node in pve.values())
    names = [hosts[k]['guacamole']['name'] for k in pve if 'guacamole' in hosts.get(k, {})]
    assert 'HomeOne' in names and 'Homeone' not in names


# ── profiles and the one ip (D2) ─────────────────────────────────────────────────────────────────────────────────

def test_profile_applied_own_fields_win():
    m = {'profiles': {'p': {'pve_guest': {'cores': 8, 'memory_mb': 4096}, 'base': {'install_desktop': False}}},
         'hosts': {'r': {'hostname': 'r', 'platform': 'pve_vm', 'profile': 'p', 'roles': ['pve_guest', 'base'],
                         'pve_guest': {'vmid': 9, 'cores': 2}}}}
    r = dv.resolve_profiles(m)['hosts']['r']
    assert 'profile' not in r and 'profiles' not in dv.resolve_profiles(m)
    assert r['pve_guest'] == {'cores': 2, 'memory_mb': 4096, 'vmid': 9}
    assert r['base'] == {'install_desktop': False}
    assert m['hosts']['r']['pve_guest'] == {'vmid': 9, 'cores': 2}, 'input not mutated'


def test_unknown_profile_is_an_error():
    with pytest.raises(ValueError, match='unknown profile'):
        dv.resolve_profiles({'hosts': {'r': {'hostname': 'r', 'profile': 'nope'}}})


def test_proxy_upstream_ip_from_host_ip():
    v = dv.definitions_views({'hosts': {
        'nas': {'hostname': 'nas', 'ip': '10.0.0.5', 'platform': 'appliance', 'roles': [],
                'proxy': [{'subdomain': 'a'}, {'subdomain': 'b', 'upstream_ip': '10.0.0.9'}]},
        'one': {'hostname': 'one', 'ip': '10.0.0.6', 'platform': 'appliance', 'roles': [],
                'proxy': {'subdomain': 'c'}}}})
    nas = v['host_definitions']['nas']
    assert [p['upstream_ip'] for p in nas['proxy']] == ['10.0.0.5', '10.0.0.9']
    assert v['host_definitions']['one']['proxy']['upstream_ip'] == '10.0.0.6'
    assert 'ip' not in nas, 'host_definitions entries keep their legacy shape (no ip field)'


def test_runner_profile_reaches_vm_definitions():
    vm = gen.load()['vm_definitions']
    runners = {k: e for k, e in dv.resolve_profiles(gen.load_model(ROOT))['hosts'].items()
               if 'ledgr_runners' in (e.get('groups') or [])}
    assert len(runners) == 4
    for k in runners:
        assert vm[k]['vm_cores'] == 8 and vm[k]['node_version'] == '{{ ledgr_node_version }}'
        assert 'postgres_test' in vm[k]['roles'] and vm[k]['backup']['none']
        assert vm[k]['beszel']['agent'] == 'binary' and vm[k]['beszel']['name'].startswith('Ledgr-Test')


def test_a_profile_shares_the_roles_groups_and_registrations():
    m = {'profiles': {'p': {'platform': 'pve_vm', 'groups': ['g'], 'roles': ['pve_guest', 'base'],
                            'beszel': {'agent': 'binary'}, 'backup': {'none': 'shared'}}},
         'hosts': {'a': {'profile': 'p', 'hostname': 'a', 'beszel': {'name': 'A'}},
                   'b': {'profile': 'p', 'hostname': 'b', 'roles': ['pve_guest'], 'backup': {'none': 'own'}}}}
    hosts = dv.resolve_profiles(m)['hosts']
    assert hosts['a'] == {'hostname': 'a', 'platform': 'pve_vm', 'groups': ['g'], 'roles': ['pve_guest', 'base'],
                          'beszel': {'agent': 'binary', 'name': 'A'}, 'backup': {'none': 'shared'}}
    assert hosts['b']['roles'] == ['pve_guest'] and hosts['b']['backup'] == {'none': 'own'}
    hosts['a']['groups'].append('x')
    assert hosts['b']['groups'] == ['g'], 'each host gets its own copy'


@pytest.mark.parametrize('field', ['hostname', 'ip', 'mac', 'proxy'])
def test_a_profile_cannot_share_what_is_one_machines_own(monkeypatch, model, field):
    changed = copy.deepcopy(model)
    changed['profiles']['ledgr_runner'][field] = 'x'
    monkeypatch.setattr(check.definitions, 'load_model', lambda root: changed)
    assert any("profile ledgr_runner: ['%s'] cannot be shared" % field in p for p in check.run(ROOT)[0])


# ── thresholds (plan O3): page -> beszel.alerts here, the health_* half in test_inventory_model.py ─────────────────

def test_threshold_pages_become_beszel_alerts():
    v = dv.definitions_views(dv.resolve_profiles({
        'profiles': {'p': {'thresholds': {'cpu': {'page': False, 'load_multiplier': 3}}}},
        'hosts': {
            'vm': {'hostname': 'vm', 'platform': 'pve_vm', 'roles': ['pve_guest'], 'profile': 'p',
                   'pve_guest': {'vmid': 9}, 'beszel': {'agent': 'binary'}},
            'nas': {'hostname': 'nas', 'platform': 'appliance', 'roles': [],
                    'beszel': {'agent': 'binary', 'alerts': {'Temperature': 95}},
                    'thresholds': {'memory': {'warn': 95, 'page': 95}, 'disk': {'warn': 70}}},
            'bare': {'hostname': 'bare', 'platform': 'appliance', 'roles': [], 'thresholds': {'disk': {'page': 90}}}}}))
    assert v['vm_definitions']['vm']['beszel'] == {'agent': 'binary', 'alerts': {'CPU': False}}
    assert v['host_definitions']['nas']['beszel']['alerts'] == {'Temperature': 95, 'Memory': 95}
    assert 'beszel' not in v['host_definitions']['bare']


def test_real_thresholds_warn_no_later_than_page(model):
    shared = yaml.safe_load((ROOT / 'group_vars/all/38_monitoring_thresholds.yaml').read_text())['monitoring_thresholds']
    for key, e in dv.resolve_profiles(model)['hosts'].items():
        for kind in ('disk', 'memory'):
            levels = {**shared[kind], **e.get('thresholds', {}).get(kind, {})}
            assert levels['page'] is False or levels['warn'] <= levels['page'], (key, kind)


def test_schema_thresholds():
    bz = {'agent': 'binary'}
    ok = {'disk': {'warn': 70, 'page': 80}, 'memory': {'page': False}, 'cpu': {'page': False, 'load_multiplier': 2.5}}
    assert _errors(_one(thresholds=ok, beszel={**bz, 'alerts': {'Temperature': 95}})) == []
    assert _errors(_one(thresholds={'disk': {'page': False}})), 'maintain_health needs a number for critical'
    assert _errors(_one(thresholds={'disk': {'warn': 101}})) and _errors(_one(thresholds={'swap': {'warn': 5}}))
    for name in ('Disk', 'Memory', 'CPU'):
        assert _errors(_one(beszel={**bz, 'alerts': {name: 95}})), name


# ── schema rules ─────────────────────────────────────────────────────────────────────────────────────────────────

def _errors(doc):
    return [e.message for e in jsonschema.Draft202012Validator(SCHEMA).iter_errors(doc)]


def _one(**host):
    base = {'hostname': 'h1', 'platform': 'pve_vm', 'roles': [], 'groups': ['ubuntu']}
    base.update(host)
    return {'hosts': {'h1': {k: v for k, v in base.items() if v is not None}}}


def test_schema_accepts_minimal_host():
    assert _errors(_one()) == []


def test_schema_role_needs_its_block():
    assert _errors(_one(roles=['docker_stacks']))


def test_schema_block_needs_its_role():
    assert _errors(_one(docker_stacks={'stacks': ['infra']}))


def test_schema_rejects_unknown_field():
    assert _errors(_one(vm_cores=4))


def test_schema_rejects_a_misspelled_firewall_or_nfs_key():
    """`source:` for `src:` used to pass, and the port was then open to everyone."""
    def firewall(rule):
        return _errors(_one(roles=['firewall'], firewall={'rules': [rule]}))

    def nfs(mount):
        return _errors(_one(roles=['nfs'], nfs={'mounts': [mount]}))

    rule = {'port': '80', 'src': '192.0.2.0/24', 'proto': 'tcp', 'comment': 'x'}
    mount = {'src': 'h:/x', 'path': '/x', 'opts': 'ro'}
    assert firewall(rule) == [] and nfs(mount) == []
    assert firewall({'port': '80', 'source': '192.0.2.0/24'})
    assert firewall({**rule, 'proto': 'TCP'})
    assert nfs({'src': 'h:/x', 'path': '/x', 'options': 'ro'})


def test_the_firewall_and_nfs_roles_know_the_keys_of_the_schema():
    props = SCHEMA['$defs']['host']['properties']

    def spec(role, option):
        options = yaml.safe_load((ROOT / 'roles' / role / 'meta' / 'argument_specs.yaml').read_text())
        return set(options['argument_specs']['main']['options'][option]['options'])

    assert spec('firewall', 'firewall_rules') == set(props['firewall']['properties']['rules']['items']['properties'])
    for key in ('exports', 'mounts'):
        assert spec('nfs', 'nfs_' + key) == set(props['nfs']['properties'][key]['items']['properties'])


def test_schema_rejects_unknown_role():
    assert _errors(_one(roles=['bootstrap']))


def test_schema_pve_node_needs_ip():
    assert _errors(_one(platform='bare_metal', roles=['pve_node'], pve_node={}))
    assert _errors(_one(platform='bare_metal', roles=['pve_node'], pve_node={}, ip='10.0.0.1')) == []


def test_schema_templated_numbers():
    ok = _one(roles=['pve_guest'], pve_guest={'vmid': '{{ (vm_test_slot_base + 1) | int }}', 'cores': 2})
    assert _errors(ok) == []
    assert _errors(_one(roles=['pve_guest'], pve_guest={'vmid': 'four hundred'}))


# ── derivations on small inputs ──────────────────────────────────────────────────────────────────────────────────

def _v2(**hosts):
    return {'hosts': hosts}


def test_fqdn_derived_and_override():
    v = dv.definitions_views(_v2(
        a={'hostname': 'a', 'platform': 'pve_vm', 'roles': ['pve_guest'], 'pve_guest': {'vmid': 1}},
        b={'hostname': 'b', 'domain': 'ext', 'platform': 'cloud', 'roles': []},
        c={'fqdn': 'c{{ i }}.{{ vault_vm_search_domain }}', 'platform': 'pve_vm', 'roles': ['pve_guest'],
           'pve_guest': {'vmid': 2}}))
    assert v['vm_definitions']['a']['vm_hostname'] == 'a.{{ vault_vm_search_domain }}'
    assert v['host_definitions']['b']['vm_hostname'] == 'b.{{ vault_domain_ext }}'
    assert v['vm_definitions']['c']['vm_hostname'] == 'c{{ i }}.{{ vault_vm_search_domain }}'


def test_something_sets_up_every_role_a_host_lists():
    """A role nothing applies to that kind of machine would look done. The sets: what tasks/vm/bootstrap_vm.yaml (VMs built
    here) and tasks/host/bootstrap_host.yaml do, and the roles other playbooks handle."""
    elsewhere = {'pve_guest', 'pve_lxc', 'pve_hardware', 'pve_node', 'unraid_host', 'docker_stacks'}
    vm = {'base', 'firewall', 'docker_host', 'nfs', 'vip', 'node_runtime', 'postgres_test', 'iventoy', 'amp'}
    other = {'base', 'docker_host', 'crowdsec_bouncer'}
    assert elsewhere | vm | other == set(dv.ROLE_ORDER)
    for key, host in dv.resolve_profiles(gen.load_model())['hosts'].items():
        done = elsewhere | (vm if 'pve_guest' in host['roles'] else other)
        assert set(host['roles']) <= done, key


def test_who_runs_what_by_full_host_name():
    guest = {'platform': 'pve_vm', 'roles': ['pve_guest', 'docker_stacks']}
    v = dv.definitions_views(_v2(
        web=dict(guest, hostname='web', pve_guest={'vmid': 1}, docker_stacks={'stacks': ['b', 'a']}),
        test=dict(guest, hostname='test', pve_guest={'vmid': 2, 'vlan_tag': 9}, docker_stacks={'stacks': ['a']}),
        nas={'hostname': 'nas', 'platform': 'bare_metal', 'roles': []}), 'lan', 'ext')
    assert v['stack_roles'] == {'web': ['b', 'a'], 'test': ['a']}
    assert v['host_roles'] == {'web.lan': 'web', 'web.ext': 'web'}
    assert v['stack_assignments'] == {'web.lan': ['b', 'a'], 'web.ext': ['b', 'a']}


def test_addresses_for_dozzle_and_the_scripts_on_liberty():
    agent = {'platform': 'bare_metal', 'roles': [], 'dozzle': {'role': 'agent'}}
    media = {'subdomain': 'media', 'locations': [{'path': '/'}, {'path': '^~ /sonarr', 'port': 1}, {'path': '^~ /radarr', 'port': 2}]}
    v = dv.definitions_views(_v2(
        liberty=dict(agent, hostname='liberty', ip='10.0.0.3', proxy=[{'subdomain': 'x'}, media]),
        cloud=dict(agent, hostname='cloud', dozzle={'role': 'agent', 'address': '10.0.0.1'}),
        core=dict(agent, hostname='core', vip={'address': '10.0.0.2'}),
        hub=dict(agent, hostname='hub', dozzle={'role': 'hub'})))
    assert v['dozzle_remote_agent_env'] == '10.0.0.1:7007,10.0.0.2:7007,10.0.0.3:7007'
    assert v['arr_local_urls'] == {'sonarr': 'http://localhost:1/sonarr', 'radarr': 'http://localhost:2/radarr'}


def test_pool_exclusion_rule():
    node = {'platform': 'bare_metal', 'roles': ['pve_node'], 'pve_node': {}, 'ip': 'x'}
    guest = {'platform': 'pve_vm', 'roles': ['pve_guest']}
    v = dv.definitions_views(_v2(
        n1=dict(node, hostname='n1'),
        n2=dict(node, hostname='n2', pve_node={'standalone': True}),
        keep=dict(guest, hostname='keep', pve_guest={'vmid': 300, 'node': 'n1'}, backup={'pbs': 'pool'}),
        out=dict(guest, hostname='out', pve_guest={'vmid': 200, 'node': 'n1'}, backup={'none': 'disposable'}),
        alone=dict(guest, hostname='alone', pve_guest={'vmid': 900, 'node': 'n2'}, backup={'none': 'x'}),
        tagged=dict(guest, hostname='tagged', pve_guest={'vmid': 1300, 'node': 'n1', 'vlan_tag': 1683},
                    backup={'none': 'x'})))
    assert v['pve_pool_exclude_vmids'] == [200]


def test_ha_from_guest_and_hardware_blocks():
    v = dv.definitions_views(_v2(
        g={'hostname': 'g', 'platform': 'pve_vm', 'roles': ['pve_guest'],
           'pve_guest': {'vmid': 400, 'ha': {'state': 'started'}}},
        hw={'hostname': 'hw', 'platform': 'pve_vm', 'roles': ['pve_hardware'],
            'pve_hardware': {'vmid': 602, 'cores': 2, 'ha': {'state': 'started'}}}))
    assert v['ha_resources'] == [{'vmid': 400, 'name': 'g', 'state': 'started'},
                                 {'vmid': 602, 'name': 'hw', 'state': 'started'}]
    assert 'ha' not in v['host_definitions']['hw']['vm_hardware']


def test_ha_optional_keys_pass_through_in_host_order():
    v = dv.definitions_views(_v2(
        b={'hostname': 'b', 'platform': 'pve_vm', 'roles': ['pve_guest'],
           'pve_guest': {'vmid': 2, 'ha': {'state': 'stopped', 'max_restart': 3, 'auto-rebalance': 0}}},
        a={'hostname': 'a', 'platform': 'pve_vm', 'roles': ['pve_guest'], 'pve_guest': {'vmid': 1}}))
    assert v['ha_resources'] == [{'vmid': 2, 'name': 'b', 'state': 'stopped', 'max_restart': 3, 'auto-rebalance': 0}]
    assert 'ha' not in v['vm_definitions']['b']


def test_schema_ha_keys():
    g = {'vmid': 1, 'ha': {'state': 'started', 'failback': 1, 'max_relocate': 2}}
    assert _errors(_one(roles=['pve_guest'], pve_guest=g)) == []
    assert _errors(_one(roles=['pve_guest'], pve_guest={'vmid': 1, 'ha': {'state': 'started', 'nope': 1}}))
    assert _errors(_one(roles=['pve_guest'], pve_guest={'vmid': 1, 'ha': {}})), 'state is required'
    assert _errors(_one(platform='pve_ct', roles=['pve_lxc'], pve_lxc={'node': 'n', 'ha': {'state': 'started'}})), \
        'ha on a CT is refused: the HA plan manages vm: resources only'


def test_vip_and_test_offset():
    vip = {'router_id': 52, 'instance': 'DOCKER_CORE', 'address': '192.0.2.50', 'test_offset': '50'}
    v = dv.definitions_views(_v2(core={'hostname': 'core', 'platform': 'pve_vm', 'roles': ['vip'], 'vip': vip}))
    assert v['vip_definitions'] == {'core': {'vrrp_router_id': 52, 'vrrp_instance': 'DOCKER_CORE',
                                             'vip': '192.0.2.50'}}
    assert v['docker_test_vip_offsets'] == {'core': '50'}
    assert _errors(_one(roles=['vip'], vip=vip)) == []
    no_offset = {k: x for k, x in vip.items() if k != 'test_offset'}
    assert _errors(_one(roles=['vip'], vip=no_offset)), 'test_offset is required'
    assert _errors(_one(roles=['vip'], vip=dict(vip, test_offset=50))), 'test_offset is a string, as the old file had'


def test_host_ips_literal_only_and_pve_node_report_fields():
    node = {'hostname': 'n1', 'platform': 'bare_metal', 'roles': ['pve_node'], 'ip': '10.0.0.10',
            'pve_node': {'wol_mac': 'aa:bb:cc:dd:ee:01', 'ups': {'mode': None, 'monitor': None}, 'offline_cpus': [4, 5]}}
    v = dv.definitions_views(_v2(
        n1=node, t={'hostname': 't', 'platform': 'pve_vm', 'roles': [], 'ip': '{{ vault_x }}'}))
    assert v['host_ips'] == {'n1': '10.0.0.10'}, 'templated ips stay out (they template only in their own plays)'
    assert v['pve_definitions']['n1']['wol_mac'] == 'aa:bb:cc:dd:ee:01'
    assert v['pve_definitions']['n1']['ups'] == {'mode': None, 'monitor': None}
    assert v['pve_definitions']['n1']['offline_cpus'] == [4, 5]
    assert _errors({'hosts': {'n1': node}}) == []
    bad = copy.deepcopy(node)
    bad['pve_node']['offline_cpus'] = [0]
    assert _errors({'hosts': {'n1': bad}}), 'CPU 0 cannot be switched off'
    bad = copy.deepcopy(node)
    bad['pve_node']['ups'] = {'mode': 'maybe'}
    assert _errors({'hosts': {'n1': bad}})
    bad['pve_node']['ups'] = {'mode': 'netclient', 'monitor': '10.0.0.17'}
    assert _errors({'hosts': {'n1': bad}}), 'monitor names a host key, never an address (D2)'


def test_repo_vip_router_ids_unique_and_no_hand_kept_pool_list():
    views = dv.definitions_views(dv.resolve_profiles(gen.load_model(ROOT)), 'l', 'e')
    ids = [x['vrrp_router_id'] for x in views['vip_definitions'].values()]
    assert len(ids) == len(set(ids)) == 3
    assert yaml.safe_load((ROOT / 'group_vars/all/30_pve_platform.yaml').read_text()).get('pve_pool_exclude_vmids') is None


def test_views_do_not_mutate_input(model):
    resolved = dv.resolve_profiles(model)
    before = copy.deepcopy(resolved)
    dv.definitions_views(resolved, 'l', 'e')
    assert resolved == before


# ── parked (tasks/pve/parked_hosts.yaml reads parked: true from the definitions) ───────────────────────

check_vm = _load('check_vm_definitions', 'scripts/check_vm_definitions.py')
_PARKED_VM = {'hostname': 'idle', 'platform': 'pve_vm', 'roles': ['pve_guest'], 'groups': ['ubuntu'],
              'mac': '02:00:00:00:05:07', 'ip': '10.0.0.57',
              'pve_guest': {'vmid': 507, 'name': 'idle'}, 'backup': {'none': 'disposable'},
              'parked': True, 'parked_reason': 'off until the new disk arrives'}
_PARKED_CT = {'hostname': 'logs', 'platform': 'pve_lxc', 'roles': ['pve_lxc'], 'groups': ['debian'],
              'pve_lxc': {'node': 'n1', 'vmid': 601}, 'backup': {'none': 'x'},
              'parked': True, 'parked_reason': 'not needed this winter'}


def test_the_unifi_record_of_a_host_takes_its_own_mac_and_ip():
    ct = dict(copy.deepcopy(_PARKED_CT), mac='02:00:00:00:06:01', ip='10.0.0.61', unifi={'name': 'Logs'})
    v = dv.definitions_views(_v2(logs=ct), 'l', 'e')
    assert v['host_definitions']['logs']['unifi'] == {'name': 'Logs', 'mac': '02:00:00:00:06:01', 'ip': '10.0.0.61'}
    assert v['host_definitions']['logs']['lxc'] == {'node': 'n1', 'vmid': 601}


def test_schema_a_container_needs_its_vmid():
    ct = dict(copy.deepcopy(_PARKED_CT), pve_lxc={'node': 'n1'})
    assert [e for e in jsonschema.Draft202012Validator(SCHEMA).iter_errors(_v2(logs=ct))]


def test_schema_parked_needs_a_reason():
    assert _errors(_one(parked=True, parked_reason='waiting for parts')) == []
    assert _errors(_one(parked=False)) == []
    assert _errors(_one(parked=True))                       # no reason
    assert _errors(_one(parked=True, parked_reason='  '))   # blank reason
    assert _errors(_one(parked_reason='why'))               # a reason without the flag
    assert _errors(_one(parked='yes', parked_reason='x'))   # a boolean, not a string


def test_schema_parked_is_not_on_demand():
    assert _errors(_one(parked=True, parked_reason='x', groups=['ubuntu', 'on_demand']))
    assert _errors(_one(parked=False, groups=['on_demand'])) == []


def test_parked_host_validates_and_is_emitted():
    model = _v2(idle=copy.deepcopy(_PARKED_VM), logs=copy.deepcopy(_PARKED_CT))
    assert [e for e in jsonschema.Draft202012Validator(SCHEMA).iter_errors(model)] == []
    v = dv.definitions_views(model, 'l', 'e')
    vm, ct = v['vm_definitions']['idle'], v['host_definitions']['logs']
    assert vm['parked'] is True and vm['parked_reason'] == 'off until the new disk arrives'
    assert ct['parked'] is True and ct['parked_reason'] == 'not needed this winter'
    assert v['all_definitions']['idle']['parked'] is True


def test_unparked_host_has_no_parked_keys():
    v = dv.definitions_views(_v2(a={'hostname': 'a', 'platform': 'pve_vm', 'roles': ['pve_guest'],
                                    'pve_guest': {'vmid': 1}}), 'l', 'e')
    assert 'parked' not in v['vm_definitions']['a'] and 'parked_reason' not in v['vm_definitions']['a']


def test_check_vm_definitions_accepts_parked_from_hosts_model(monkeypatch, capsys):
    model = _v2(idle=copy.deepcopy(_PARKED_VM), logs=copy.deepcopy(_PARKED_CT))
    monkeypatch.setattr(check_vm.definitions, 'load', lambda: dv.definitions_views(model, 'l', 'e'))
    assert check_vm.main() == 0, capsys.readouterr().out


def test_schema_a_vm_has_groups_or_an_unmanaged_reason():
    """Outside the inventory nothing updates or checks a VM (the Ledgr runners and iVentoy, found 2026-12-01)."""
    def vm(groups=None, unmanaged=None):
        return _errors(_one(roles=['pve_guest'], pve_guest={'vmid': 1}, groups=groups, unmanaged=unmanaged))
    assert vm(groups=['ubuntu']) == [] and vm(unmanaged='never built') == []
    assert vm() and vm(groups=[]) and vm(unmanaged=' ')
    assert vm(groups=['ubuntu'], unmanaged='never built')

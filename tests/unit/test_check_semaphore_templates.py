"""scripts/check_semaphore_templates.py schedule_problems: registry pauses must be explicit and explained."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('check_semaphore_templates', ROOT / 'scripts' / 'check_semaphore_templates.py')
chk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chk)


def _t(*sched):
    return [{'name': 'Maintain — Example', 'schedule': list(sched)}]


def test_plain_and_paused_schedules_pass():
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'name': 'Sun'})) == []
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'active': False, 'paused_reason': 'owner pause'})) == []


def test_pause_without_reason_fails():
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'active': False})) == [
        'Maintain — Example @ 0 1 * * 0: a paused schedule (active: false) needs a paused_reason']
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'active': False, 'paused_reason': '  '}))


def test_active_true_reason_without_pause_and_unknown_keys_fail():
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'active': True}))
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'paused_reason': 'x'}))
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'enabled': False}))
    assert chk.schedule_problems(_t({'name': 'no cron'}))
    assert chk.schedule_problems(_t({'cron': '*/5 * * * *', 'on_commit': False}))
    assert chk.schedule_problems(_t({'cron': '*/5 * * * *', 'on_commit': True})) == []


def test_the_registry_passes():
    import yaml
    reg = yaml.safe_load((ROOT / 'vars' / 'configs' / 'semaphore_templates.yaml').read_text())
    assert chk.schedule_problems(reg['semaphore_templates']) == []
    assert chk.object_problems(reg) == []


# ── the form of a template (survey) ─────────────────────────────────────────────────────────────────────────────

def _form(*fields, **template):
    return chk.survey_problems([dict(template, name='Build — X', survey=list(fields))])


def test_good_form_passes():
    assert _form({'name': 'a', 'title': 'A', 'type': 'enum', 'values': ['no', 'yes'], 'default': 'no', 'required': True},
                 {'name': 'b', 'title': 'B', 'type': 'enum', 'values': [{'name': 'Bee', 'value': 'b'}]},
                 {'name': 'c', 'title': 'C', 'required': True, 'description': 'typed'}) == []


def test_bad_form_fields_fail():
    enum = {'name': 'a', 'title': 'A', 'type': 'enum'}
    for bad in (dict(enum), dict(enum, values=[True, False]), dict(enum, values=['x'], default='y'),
                {'name': 'a', 'title': 'A', 'values': ['x']}, {'name': 'a', 'title': 'A', 'type': 'secret'},
                {'name': 'a'}, {'name': 'a', 'title': 'A', 'default_value': 'x'}):
        assert _form(bad), bad
    assert _form({'name': 'a', 'title': 'A'}, {'name': 'a', 'title': 'A'}) == ["Build — X: form field 'a': listed twice"]


def test_a_scheduled_template_may_not_depend_on_its_form():
    need = {'name': 'a', 'title': 'A', 'required': True}
    assert _form(need, schedule=[{'cron': '0 1 * * 0'}])
    assert _form(dict(need, default='x'), schedule=[{'cron': '0 1 * * 0'}]) == []


def test_the_name_shows_whether_a_job_has_a_form():
    form = [{'name': 'a', 'title': 'A'}]
    good = [{'name': 'Deploy — X [Y] ▾', 'survey': form}, {'name': 'Deploy — Z [Y]'}, {'name': 'Deploy — W', 'survey': []}]
    assert chk.form_mark_problems(good) == []
    for bad in ({'name': 'Deploy — X [Y]', 'survey': form}, {'name': 'Deploy — X▾', 'survey': form},
                {'name': 'Deploy — Z [Y] ▾'}, {'name': 'Deploy — ▾ Z'}):
        assert len(chk.form_mark_problems([bad])) == 1, bad


def test_every_form_has_the_one_dry_run_field():
    field = {'name': 'dry_run', 'title': 'Dry run', 'type': 'enum', 'values': ['no', 'yes'], 'default': 'no'}

    def problems(shared=(field,), envs=(), **job):
        return chk.dry_run_problems({'semaphore_template_defaults': {'survey': list(shared)}, 'semaphore_environments': list(envs),
                                     'semaphore_templates': [dict(job, name='Build — X')]})
    assert problems() == problems(survey=[{'name': 'a', 'title': 'A'}], arguments='["-e","a=b"]') == []
    for shared in ((), (dict(field, default='yes'),), (dict(field, values=['no', 'yes', 'maybe']),), (dict(field, name='check'),)):
        assert len(problems(shared)) == 1, shared
    assert len(problems(survey=[field])) == len(problems(arguments='["-e","dry_run=yes"]')) == 1
    assert len(problems(envs=[{'name': 'e', 'json': {'dry_run': 'yes'}}], environment='e')) == 1


def test_a_name_is_verb_target_detail():
    good = ('Download — Series', 'Renumber — VM ▾', 'Backup — Docker [Appdata + Databases] ▾', 'DR — Rebuild [VM] ▾')
    assert chk.name_problems([{'name': n} for n in good]) == []
    for bad in ('Backup Docker', 'Backup - Docker', 'backup — Docker', 'Backup — Docker (Appdata)[x]', 'Backup — [Docker]',
                'Backup — Docker ▾ [Appdata]', 'Backup — Docker [All]'):
        assert len(chk.name_problems([{'name': bad}])) == 1, bad


def test_two_jobs_for_one_playbook_and_login_need_a_reason():
    a, b = ({'name': n, 'playbook': 'x.yaml', 'inventory': 'ssh'} for n in ('Update — A', 'Update — B'))
    assert len(chk.own_job_problems([a, b], {})) == 2
    assert chk.own_job_problems([a, b], {'Update — A': 'why', 'Update — B': 'why'}) == []
    assert chk.own_job_problems([a, dict(b, inventory='other')], {}) == []      # another login
    assert chk.own_job_problems([a, dict(b, playbook='y.yaml')], {}) == []
    assert chk.own_job_problems([a], {'Update — A': 'why'}) == ['OWN_JOB Update — A: not needed any more, delete it']


def test_the_first_word_of_the_name_decides_the_tab():
    import yaml
    reg = yaml.safe_load((ROOT / 'vars' / 'configs' / 'semaphore_templates.yaml').read_text())
    assert chk.view_problems(reg['semaphore_templates']) == []
    assert {v['title'] for v in reg['semaphore_views']} == set(chk.VIEW_OF_VERB.values())     # no empty tab
    assert len(chk.view_problems([{'name': 'Build — X', 'view': 'Deploy'}, {'name': 'Frobnicate — X', 'view': 'Deploy'}])) == 2


HEADER = '''---
# Category: Deploy
# Summary with -e semi=colon in a usage line.
#   size=<n>        — how big
#   place (string)  — where
#   vault_x_token   — a vault key, not an option
- name: First play   # -e not_in_the_header=1
'''


def test_the_options_of_a_playbook_are_read_from_its_header():
    assert chk.documented_options(HEADER) == {'semi', 'size', 'place'}


def test_an_option_needs_a_field_a_fixed_value_or_a_reason():
    def left(no_field=None, **job):
        reg = {'semaphore_templates': [dict({'name': 'Deploy — X', 'playbook': 'x.yaml', 'environment': 'e'}, **job)],
               'semaphore_environments': [{'name': 'e', 'json': {'place': 'here'}}]}
        return chk.options_without_a_field(reg, {'x.yaml': HEADER}, no_field or {})
    assert len(left()) == 2                                             # the environment sets place
    form = [{'name': 'size', 'title': 'Size'}]
    assert len(left(survey=form)) == 1
    assert left(survey=form, arguments='["-e","semi=colon"]') == []
    assert left({'x.yaml': {'semi': 'why'}}, survey=form) == []
    assert left({chk.ANY: {'semi': 'why'}}, survey=form) == []
    stale = left({'x.yaml': {'semi': 'why', 'size': 'why'}}, survey=form)
    assert stale == ['NO_FIELD x.yaml size: not needed any more, delete it']


def test_an_option_that_only_a_shared_file_mentions_needs_one_too():
    """update_delay_days stood in group_vars only, so no form had it and the check said nothing (2027-01-02)."""
    shared = {'group_vars/all.yaml': '# changed for one run with -e wait_days=0\nx: 1\n',
              'shared.yaml': '#   prune_up=true   also those\n- shell: jq -e errors=1; run other_thing=yes\n  msg: pass -e vault_a_b=1\n'}

    def left(no_field=None, survey=()):
        reg = {'semaphore_templates': [{'name': 'Deploy — X', 'playbook': 'x.yaml', 'survey': list(survey)}]}
        return [p.split(' can be')[0] for p in chk.shared_options_without_a_field(reg, shared, no_field or {})]
    assert left() == ['shared.yaml: prune_up', 'group_vars/all.yaml: wait_days']
    assert left({chk.ANY: {'prune_up': 'why'}}, [{'name': 'wait_days'}]) == []


def test_every_option_can_be_chosen_in_semaphore():
    import yaml
    reg = yaml.safe_load((ROOT / 'vars' / 'configs' / 'semaphore_templates.yaml').read_text())
    texts = chk.playbook_texts(reg['semaphore_templates'])
    assert 'vm_state' in chk.documented_options(texts['build_ubuntu.yaml'])
    assert chk.options_without_a_field(reg, texts) == []
    assert chk.shared_options_without_a_field(reg, chk.shared_texts()) == []
    # A field for a test slot offers exactly the slots that exist
    slots = yaml.safe_load((ROOT / 'group_vars/all/30_pve_platform.yaml').read_text())['vm_test_slot_count']
    offered = [f['values'] for t in reg['semaphore_templates'] for f in t.get('survey') or [] if f['name'] == 'vm_index']
    assert offered == [[str(n) for n in range(slots)]] * 2


def test_an_old_name_belongs_to_one_renamed_template():
    new = {'name': 'New', 'renamed_from': 'Old'}
    assert chk.rename_problems([new, {'name': 'Other'}]) == []
    assert len(chk.rename_problems([new, {'name': 'Old'}])) == 1
    assert len(chk.rename_problems([new, {'name': 'Newer', 'renamed_from': 'Old'}])) == 1


def test_unused_environment_fails():
    reg = _reg()
    assert chk.unused_environments(reg) == []
    reg['semaphore_environments'].append({'name': 'old', 'json': {}})
    assert len(chk.unused_environments(reg)) == 1


def test_the_forms_only_offer_what_exists():
    """The machines come from hosts.yaml; the database servers are named a second time and may not fall behind."""
    import yaml
    load = lambda p: yaml.safe_load((ROOT / p).read_text())  # noqa: E731
    templates = load('vars/configs/semaphore_templates.yaml')['semaphore_templates']
    lists = chk.form_lists()
    assert chk.survey_problems(templates, lists) == []
    machines = {name for names in lists.values() for name in names if isinstance(name, str)}
    assert chk.typed_machine_lists(templates, machines) == []
    defs = chk.definitions.load()
    on_hosts = {s for m in load('vars/definitions/hosts.yaml')['host_model']['hosts'].values()
                for s in m.get('docker_stacks', {}).get('stacks', [])}
    assert {s['value'] for s in lists['stacks']} == on_hosts and len(lists['stacks']) == len(on_hosts)
    assert any(s['value'] == 'media_tools' and 'profilarr' in s['name'] for s in lists['stacks'])
    offered = {c['value'] for c in lists['unraid_containers']}
    assert offered == {c for names in defs['unraid_update_containers'].values() for c in names}
    assert 'sonarr' in offered and not offered & set(defs['update_exclude_containers'])
    vms = defs['vm_definitions']
    assert set(lists['build']) == set(vms) - {'freshjams'}    # not built here
    assert set(lists['stack_vms']) == {n for n, v in vms.items() if v.get('stacks')}
    assert lists['amp_vms'] == [n for n, v in vms.items() if 'amp' in v['roles']] == lists['amp_hosts'] == ['amp']
    everything = {**vms, **defs['host_definitions']}
    assert set(lists['setup']) == {n for n, m in everything.items() if 'base' in m['roles'] and not m.get('unmanaged')}
    assert set(lists['pve_nodes']) == set(defs['pve_definitions'])
    servers = set(load('vars/definitions/db_servers.yaml')['db_servers'])
    offered = {f['name']: {v if isinstance(v, str) else v['value'] for v in f['values']} for t in templates for f in t.get('survey') or []
               if t['playbook'] in ('restore_databases.yaml', 'backup_databases.yaml') and f.get('type') == 'enum'}
    assert offered == {'hosts_variable': servers, 'only_server': servers, 'skip_pre_backup': {'no', 'yes'}}


def test_the_restore_forms_offer_what_the_playbooks_accept():
    defs = chk.definitions.load()
    lists, apps, vms = defs['form_lists'], defs['app_definitions'], defs['vm_definitions']
    assert {a['value'] for a in lists['apps']} == {n for n, a in apps.items() if a.get('stack') or a.get('containers')}
    # one machine each, or restore_app.yaml could not tell where the app runs
    assert all(a['name'].count('(') == 1 and '()' not in a['name'] and ',' not in a['name'] for a in lists['apps'])
    assert set(lists['image_vms']) == {n for n, v in vms.items() if 'vm_name' in v and 'pbs' in v.get('backup', {})}
    assert {'core', 'liberty', 'sentinel', 'amp'} <= set(lists['restore_hosts'])


def test_the_machine_forms_offer_only_what_iac_manages():
    defs = chk.definitions.load()
    lists, hosts = defs['form_lists'], defs['host_definitions']
    vms = {k: v for k, v in defs['vm_definitions'].items() if not v.get('unmanaged')}
    containers = {k for k, h in hosts.items() if 'lxc' in h}
    assert set(lists['guests']) == set(vms) | containers and containers
    assert set(lists['hardware_guests']) == set(vms) | containers | {k for k, h in hosts.items() if 'vm_hardware' in h}
    assert not {'freshjams', 'test-vm'} & set(lists['hardware_guests'])


def test_only_this_machine_offers_exactly_the_machines_of_the_job():
    """What only_host offers = the hosts of the job's hosts_variable that its --limit leaves in."""
    import json
    import re
    import sys

    import yaml
    sys.path.insert(0, str(ROOT / 'filter_plugins'))
    import inventory_model as im
    from definitions_views import resolve_profiles
    registry = yaml.safe_load((ROOT / 'vars/configs/semaphore_templates.yaml').read_text())
    model = yaml.safe_load((ROOT / 'vars/definitions/hosts.yaml').read_text())['host_model']
    groups = im.flat_groups(im.build_inventory(resolve_profiles(model), 'lan', 'example'))
    env = {e['name']: e['json'] for e in registry['semaphore_environments']}
    lists, checked = chk.form_lists(), []
    for t in registry['semaphore_templates']:
        for field in [f for f in t.get('survey') or [] if f['name'] == 'only_host']:
            args = ' '.join(json.loads(t.get('arguments') or '[]'))
            pattern = re.findall(r'hosts_variable=(\S+)', args) or [env[t['environment']]['hosts_variable']]
            covers = {h for g in pattern[-1].split(':') for h in groups[g]}
            for limit in re.findall(r'--limit (\S+)', args):
                covers &= {h for g in limit.split(':') if g[0] != '!' for h in groups.get(g, [])}
                covers -= {h for g in limit.split(':') if g[0] == '!' for h in groups[g[1:]]}
            offered = lists[chk.FORM_LIST.fullmatch(field['values'])[1]]
            assert sorted(offered) == sorted(h.split('.')[0] for h in covers), t['name']
            checked.append(t['name'])
    assert len(checked) == 6


def test_a_form_takes_its_machines_from_the_generated_lists():
    field = {'name': 'a', 'title': 'A', 'type': 'enum', 'values': '{{ form_lists.setup }}'}
    form = [{'name': 'Apply — X ▾', 'survey': [field]}]
    assert chk.survey_problems(form, {'setup': ['core', 'vps']}) == []
    assert chk.survey_problems([{'name': 'Apply — X ▾', 'survey': [dict(field, default='gone')]}], {'setup': ['core']})
    assert len(chk.survey_problems(form, {'build': ['core']})) == 1
    assert len(chk.survey_problems([{'name': 'Apply — X ▾', 'survey': [dict(field, values='core')]}], {'setup': ['core']})) == 1
    typed = [{'name': 'Apply — X ▾', 'survey': [dict(field, values=['core', 'other'])]}]
    assert len(chk.typed_machine_lists(typed, {'core'})) == 1 and chk.typed_machine_lists(form, {'core'}) == []


# ── project objects (plan PR 21) ─────────────────────────────────────────────────────────────────────────────────

def _reg(**over):
    reg = {
        'semaphore_template_defaults': {'vault_key': 'vault'},
        'semaphore_keys': [{'name': 'vault', 'type': 'login_password'}, {'name': 'k', 'type': 'ssh'}],
        'semaphore_repositories': [{'name': 'R', 'git_url': 'https://example.invalid/r', 'git_branch': 'main',
                                    'ssh_key': 'k'}],
        'semaphore_views': [{'title': 'Maintenance', 'position': 0}],
        'semaphore_inventories': [{'name': 'inv', 'type': 'file', 'inventory': 'inventory.yaml', 'ssh_key': 'k',
                                   'repository': 'R'}],
        'semaphore_environments': [{'name': 'env', 'json': {'hosts_variable': 'x'}}],
        'semaphore_templates': [{'name': 'Maintain — X', 'view': 'Maintenance', 'inventory': 'inv',
                                 'environment': 'env'}],
    }
    reg.update(over)
    return reg


def test_objects_pass():
    assert chk.object_problems(_reg()) == []


def test_template_references_must_exist_in_the_registry():
    reg = _reg(semaphore_templates=[{'name': 'Maintain — X', 'view': 'Nope', 'inventory': 'gone',
                                     'environment': 'missing'}])
    assert chk.object_problems(reg) == [
        "Maintain — X: unknown view 'Nope' (not in semaphore_views)",
        "Maintain — X: unknown inventory 'gone' (not in semaphore_inventories)",
        "Maintain — X: unknown environment 'missing' (not in semaphore_environments)",
    ]


def test_duplicate_names_and_missing_sections_fail():
    reg = _reg(semaphore_views=[{'title': 'Maintenance', 'position': 0}, {'title': 'Maintenance', 'position': 1}])
    del reg['semaphore_keys']
    probs = chk.object_problems(reg)
    assert "semaphore_views: duplicate title 'Maintenance'" in probs
    assert 'semaphore_keys: missing or empty (the sync compares it with live)' in probs


def test_secret_material_fields_are_refused():
    reg = _reg(semaphore_keys=[{'name': 'vault', 'type': 'login_password', 'secret': 'x'},
                               {'name': 'k', 'type': 'ssh', 'private_key': 'x'}],
               semaphore_environments=[{'name': 'env', 'json': {}, 'password': 'x',
                                        'secrets': [{'name': 'T', 'type': 'env', 'value': 'x'}]}])
    probs = chk.object_problems(reg)
    assert any(p.startswith('semaphore_keys vault: field(s) not allowed secret') for p in probs)
    assert any(p.startswith('semaphore_keys k: field(s) not allowed private_key') for p in probs)
    assert any(p.startswith('semaphore_environments env: field(s) not allowed password') for p in probs)
    assert any('a secret must be exactly {name, type: var|env}' in p for p in probs)


def test_references_between_objects_resolve():
    reg = _reg(semaphore_inventories=[{'name': 'inv', 'type': 'file', 'inventory': 'inventory.yaml',
                                       'ssh_key': 'nokey', 'become_key': 'alsono', 'repository': 'NoRepo'}],
               semaphore_template_defaults={'vault_key': 'missing-vault'})
    probs = chk.object_problems(reg)
    assert "semaphore_inventories inv: unknown ssh_key 'nokey'" in probs
    assert "semaphore_inventories inv: unknown become_key 'alsono'" in probs
    assert "semaphore_inventories inv: unknown repository 'NoRepo'" in probs
    assert "semaphore_template_defaults.vault_key 'missing-vault' is not in semaphore_keys" in probs


def test_environment_json_must_be_a_mapping():
    reg = _reg(semaphore_environments=[{'name': 'env', 'json': '{"a": 1}'}, {'name': 'e2'}])
    probs = chk.object_problems(reg)
    assert 'semaphore_environments env: json must be a mapping' in probs
    assert 'semaphore_environments e2: no json (use {} for none)' in probs

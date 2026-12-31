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
    """The drop-downs name VMs, machines and database servers a second time: they may not fall behind."""
    import yaml
    load = lambda p: yaml.safe_load((ROOT / p).read_text())  # noqa: E731
    reg = load('vars/configs/semaphore_templates.yaml')
    forms = {t['playbook']: {f['name']: [v if isinstance(v, str) else v['value'] for v in f.get('values') or []]
                             for f in t['survey']} for t in reg['semaphore_templates'] if t.get('survey')}
    assert chk.survey_problems(reg['semaphore_templates']) == []
    vms = load('vars/definitions/vm_definitions.yaml')['vm_definitions']
    with_stacks = {n for n, v in vms.items() if v.get('stacks')}
    # amp has its own build job; freshjams is not built here
    assert set(forms['build_ubuntu.yaml']['vm_name']) == set(vms) - {'amp', 'freshjams'}
    machines = {**vms, **load('vars/definitions/host_definitions.yaml')['host_definitions']}
    assert set(forms['apply_role.yaml']['role']) == {
        n for n, m in machines.items() if 'base' in m['roles'] and not m.get('unmanaged')}
    for playbook in ('build_ubuntu.yaml', 'restore_hosts.yaml', 'dr_rebuild.yaml'):
        assert set(forms[playbook]['role']) == with_stacks, playbook
    assert set(forms['restore_databases.yaml']['hosts_variable']) == set(
        load('vars/definitions/db_servers.yaml')['db_servers'])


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

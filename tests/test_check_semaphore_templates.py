"""scripts/check_semaphore_templates.py schedule_problems: registry pauses must be explicit and explained."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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

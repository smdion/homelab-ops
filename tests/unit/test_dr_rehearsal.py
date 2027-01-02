"""DR rehearsal (plan §6 / B-DR; owner decisions D30, D31).

- The registry: the three quarterly rehearsal schedules are on, run on distinct days at 10:00, and the production DR
  templates never carry a schedule (CI guard). The scheduled restore test takes its apps from a list.
- stale_proof: the Needs Attention rule (filter_plugins/dr_rehearsal.py stale_proofs, the twin of the SQL source in
  templates/attention/attention.sql.j2) and the rendered SQL itself.
- skip_start (D30): compose.j2 keeps homelab.test.skip_start services out of a test-mode `up`, never in production.
- test_egress_findings (D30): the egress report is a warning until enforced, then a breach fails.
- verify_offsite keeps backup_offsite's restic container settings (so a check reads the same repository the same way).
- The playbooks write the rehearsal restores rows stale_proof watches and destroy the test slot only on success.
"""

import importlib.util
import re
from pathlib import Path

import jinja2
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

ROOT = Path(__file__).resolve().parents[2]


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dr = _load('filter_plugins/dr_rehearsal.py', 'dr_rehearsal')
chk = _load('scripts/check_semaphore_templates.py', 'check_semaphore_templates')

REGISTRY = yaml.safe_load((ROOT / 'vars' / 'configs' / 'semaphore_templates.yaml').read_text())['semaphore_templates']
BY_NAME = {t['name']: t for t in REGISTRY}
HEALTH = {k: v for name in ('40_health', '41_needs_attention')
          for k, v in yaml.safe_load((ROOT / 'group_vars' / 'all' / f'{name}.yaml').read_text()).items()}

# §6: one template a day, the 10th-15th of the first month of each quarter, 10:00.
REHEARSAL = {
    'Verify — VLAN [Isolation]': 10,
    'Test — Restore [Apps] ▾': 14,
    'Verify — B2 [Offsite] ▾': 15,
}


# ── the registry ────────────────────────────────────────────────────────────────────────────────────────────────

def test_rehearsal_schedules_are_quarterly_on_and_on_distinct_days():
    for name, day in REHEARSAL.items():
        sched = BY_NAME[name].get('schedule') or []
        assert len(sched) == 1, name
        assert sched[0]['cron'] == '0 10 %d 1,4,7,10 *' % day, name
        assert sched[0].get('active', True), name


def test_the_scheduled_restore_test_takes_its_apps_from_the_list():
    """A schedule fills in no form. Without a list the run would restore every app there is, also ones never tried."""
    jobs = ROOT / 'vars' / 'configs' / 'jobs' / 'restore_tests.yaml'
    apps = yaml.safe_load(jobs.read_text())['restore_test_apps']
    assert apps and len(apps) == len(set(apps))
    play = yaml.safe_load((ROOT / 'test_backup_restore.yaml').read_text())[0]
    assert 'vars/configs/jobs/restore_tests.yaml' in play['vars_files']
    pick = next(t for t in play['tasks'] if t['name'] == 'Resolve test apps list')['ansible.builtin.set_fact']['_test_apps']

    def chosen(**answers):
        env = jinja2.Environment()
        env.filters['trim'] = lambda v: str(v).strip()
        env.tests['ne'] = lambda a, b: a != b
        return yaml.safe_load(env.from_string(pick).render(restore_test_apps=apps, **answers))
    assert chosen() == chosen(test_apps='') == apps
    assert chosen(test_apps='sonarr, radarr') == ['sonarr', 'radarr']


def test_rehearsals_run_on_test_slots_only():
    assert 'vm_name=test-vm' in BY_NAME['Verify — VLAN [Isolation]']['arguments']
    # The slot is the playbook's default, and its form has no field for the VM
    job = BY_NAME['Test — Restore [Apps] ▾']
    assert 'vm_name' not in job.get('arguments', '') and 'vm_name' not in [f['name'] for f in job['survey']]
    assert "vm_name | default('test-vm')" in (ROOT / job['playbook']).read_text()


def test_production_dr_templates_never_scheduled():
    prod = [t for t in REGISTRY if t['playbook'] == 'dr_rebuild.yaml' and 'vm_name=test-vm' not in t.get('arguments', '')]
    assert {t['name'] for t in prod} == {'DR — Rebuild [VM] ▾'}
    assert all(not t.get('schedule') for t in prod)
    form = {f['name']: f for f in prod[0]['survey']}
    # The VM to overwrite and its confirmation are typed by hand: no drop-down, no default
    for name in ('vm_name', 'confirm'):
        assert form[name]['required'] and 'default' not in form[name] and 'type' not in form[name], name
        assert name + '=' not in prod[0]['arguments']
    assert chk.production_dr_scheduled(REGISTRY) == []


def test_ci_guard_refuses_a_scheduled_production_dr_even_paused():
    for sched in ({'cron': '0 1 * * 0', 'name': 'x'},
                  {'cron': '0 1 * * 0', 'name': 'x', 'active': False, 'paused_reason': 'r'}):
        bad = [dict(BY_NAME['DR — Rebuild [VM] ▾'], schedule=[sched])]
        assert chk.production_dr_scheduled(bad), sched
        ok = [dict(bad[0], arguments='["-e", "vm_name=test-vm", "-e", "role=core"]')]
        assert chk.production_dr_scheduled(ok) == [], sched


def test_registry_still_valid():
    assert chk.schedule_problems(REGISTRY) == []
    assert chk.unscheduled_not_exempt(REGISTRY) == []


# ── stale_proof ─────────────────────────────────────────────────────────────────────────────────────────────────

OPS = HEALTH['attention_proof_operations']
NOW = '2026-12-23 10:00:00'


def _row(app, op, status, ts):
    return {'application': app, 'operation': op, 'status': status, 'timestamp': ts}


def test_stale_proof_rule():
    rows = [
        _row('Test VLAN', 'isolation_verify', 'success', '2026-08-01 10:00:00'),   # 144 d: stale
        _row('Core', 'dr_rehearsal', 'success', '2026-11-11 10:00:00'),            # 42 d: fresh
        _row('Core', 'dr_rehearsal', 'success', '2026-01-11 10:00:00'),            # an older success: ignored
        _row('B2', 'offsite_verify', 'failed', '2026-01-15 10:00:00'),             # never succeeded: not listed
        _row('authentik', 'backup_restore_test', 'success', '2026-09-01 10:00:00'),
        _row('authentik', 'backup_restore_test', 'failed', '2026-12-14 10:00:00'),  # newer FAILURE: still stale (proof = success)
        _row('Core', 'dr_rebuild', 'success', '2025-01-01 10:00:00'),             # production DR: not a rehearsal proof
        _row('Docker', 'restore', 'success', '2025-01-01 10:00:00'),               # ordinary restore: not watched
    ]
    items = dr.stale_proofs(rows, OPS, NOW, HEALTH['attention_proof_stale_days'])
    assert [i['item'] for i in items] == ['Test VLAN isolation_verify', 'authentik backup_restore_test']
    assert items[0]['age_days'] == 144


def test_stale_proof_cleared_by_a_newer_success_and_boundary():
    rows = [_row('Test VLAN', 'isolation_verify', 'success', '2026-08-01 10:00:00'),
            _row('Test VLAN', 'isolation_verify', 'success', '2026-12-10 10:00:00')]
    assert dr.stale_proofs(rows, OPS, NOW, 100) == []
    edge = [_row('Core', 'dr_rehearsal', 'success', '2026-09-14 10:00:00')]  # exactly 100 d: not yet stale
    assert dr.stale_proofs(edge, OPS, NOW, 100) == []
    assert dr.stale_proofs(edge, OPS, '2026-12-23 10:00:01', 100) != []


def test_proof_operations_match_what_the_playbooks_write():
    writes = {
        'isolation_verify': 'verify_isolation.yaml',
        'dr_rehearsal': 'dr_rebuild.yaml',
        'test_restore': 'tasks/restore/amp_new_machine.yaml',
        'backup_restore_test': 'test_backup_restore.yaml',
        'offsite_verify': 'verify_offsite.yaml',
        'offline_verify': 'tasks/backup/offline_report.yaml',
    }
    assert sorted(OPS) == sorted(writes)
    for op, pb in writes.items():
        assert re.search(r"['\"]?%s['\"]?" % op, (ROOT / pb).read_text()), (op, pb)
    assert HEALTH['attention_proof_stale_days'] == 100   # D31: a quarter plus margin


def test_stale_proof_sql_renders_from_the_config():
    class _Zero(jinja2.Undefined):   # thresholds of the other sources: any number will do here
        def __int__(self):
            return 0

    env = jinja2.Environment(undefined=_Zero)
    sql = env.from_string((ROOT / 'templates' / 'attention' / 'attention.sql.j2').read_text()).render(
        dict(HEALTH, attention_proof_operations=OPS, attention_proof_stale_days=100, controller_fqdn='controller.test'))
    block = sql[sql.index("'stale_proof'"):sql.index("'stale_schedule'")]
    assert "r.status = 'success'" in block
    assert "r.operation IN (%s)" % ', '.join("'%s'" % o for o in OPS) in block
    assert 'GROUP BY r.application, r.operation' in block
    assert 'HAVING MAX(r.timestamp) < UTC_TIMESTAMP() - INTERVAL 100 DAY' in block


# ── skip_start (D30) ────────────────────────────────────────────────────────────────────────────────────────────

LISTS = _load('filter_plugins/definitions.py', 'definitions').load()
DEFS, STACKS = LISTS['container_definitions'], LISTS['stack_definitions']
SECRETS = yaml.safe_load((ROOT / 'vars' / 'secrets.yaml.example').read_text())


def _trust(value):
    if isinstance(value, str):
        return trust_as_template(value)
    if isinstance(value, dict):
        return {k: _trust(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_trust(v) for v in value]
    return value


def _compose(name, test_mode):
    c = DEFS[name]
    variables = dict(SECRETS, container_definitions=_trust({name: c}), stack_definitions=_trust(STACKS),
                     _current_stack=c['stack'], inventory_hostname='core', docker_mem_limit='1g',
                     docker_restart='unless-stopped', docker_tz='UTC', docker_puid=1000, docker_pgid=1000,
                     docker_umask='022', docker_appsdir='/opt', _test_mode=test_mode)
    text = (ROOT / 'roles' / 'docker_stacks' / 'templates' / 'compose.j2').read_text()
    return yaml.safe_load(Templar(loader=DataLoader(), variables=variables).template(trust_as_template(text)))


def test_skip_start_services_are_profiled_out_in_test_mode_only():
    for name in ('swag', 'cloudflareddns'):
        assert DEFS[name]['compose']['labels']['homelab.test.skip_start'] == 'true', name
        svc_name = DEFS[name]['compose'].get('service_name', name.replace('_', '-'))
        test = _compose(name, True)['services'][svc_name]
        prod = _compose(name, False)['services'][svc_name]
        assert test['profiles'] == ['homelab-test-skip-start'], name   # an inactive profile: `up` skips it
        assert 'profiles' not in prod, name                             # production renders are unchanged


def test_other_services_are_not_profiled_in_test_mode():
    name = 'actual-budget' if 'actual-budget' in DEFS else next(
        k for k, v in DEFS.items() if v.get('compose') and 'homelab.test.skip_start' not in v['compose'].get('labels', {})
        and not v['compose'].get('profiles'))
    svc = next(iter(_compose(name, True)['services'].values()))
    assert 'profiles' not in svc


# ── test_egress_findings (D30) ──────────────────────────────────────────────────────────────────────────────────

def test_egress_not_enforced_only_warns():
    r = dr.test_egress_findings(False, ['ghcr.io', 'lscr.io'], [0, 1], 'example.com', 0)
    assert r['errors'] == []
    assert len(r['warnings']) == 2 and 'NOT enforced' in r['summary']


def test_egress_enforced_breach_fails():
    r = dr.test_egress_findings(True, ['ghcr.io'], [0], 'example.com', 0)
    assert r['errors'] == ['example.com is reachable: outbound traffic is NOT limited to the allow-list']
    ok = dr.test_egress_findings(True, ['ghcr.io', 'lscr.io'], [0, 0], 'example.com', 1)
    assert ok['errors'] == [] and ok['warnings'] == []
    assert '2/2 registries reachable' in ok['summary'] and 'example.com blocked' in ok['summary']


def test_egress_is_enforced():
    cfg = yaml.safe_load((ROOT / 'vars' / 'configs' / 'jobs' / 'test_network.yaml').read_text())['test_egress']
    assert cfg['enforced'] is True   # the rules are in UniFi since 2026-12-30
    assert cfg['deny_probe'] not in cfg['allow_domains']


# ── verify_offsite / the playbooks ──────────────────────────────────────────────────────────────────────────────

def _play_vars(pb, idx):
    return yaml.safe_load((ROOT / pb).read_text())[idx]['vars']


def test_verify_offsite_uses_the_backup_restic_settings():
    b, v = _play_vars('backup_offsite.yaml', 1), _play_vars('verify_offsite.yaml', 1)
    for key in ('_restic_mounts', '_cache_dir', '_restic_image', '_restic_env'):
        assert v[key] == b[key], key
    assert '--hostname restic-offsite' in v['_restic_run'] and '--hostname restic-offsite' in b['_restic_run']
    assert '--name restic-verify' in v['_restic_run']   # never collides with a running backup container


def test_dr_rebuild_rehearsal_mode():
    text = (ROOT / 'dr_rebuild.yaml').read_text()
    assert "'dr_rehearsal'" in text and "else 'dr_rebuild'" in text
    plays = yaml.safe_load(text)
    destroy = next(p for p in plays if p['name'] == 'Destroy the test-pool slot after a successful rehearsal')
    task = destroy['tasks'][0]
    assert task['ansible.builtin.include_tasks'] == 'tasks/vm/destroy_vm.yaml'
    assert '_dr_is_test_slot | bool' in task['when'] and '_dr_restore_ok | bool' in task['when']
    # a rehearsal deploys in test mode (skip_start), a production rebuild does not
    restore = next(p for p in plays if p['name'] == 'Restore and deploy stacks')
    incl = next(t for t in _restore_block(restore) if t['name'] == 'Run restore-deploy-verify pipeline')
    assert 'vm_test_slot_base' in incl['vars']['_test_mode']


def _restore_block(play):
    return next(t for t in play['tasks'] if 'block' in t)['block']


def test_dr_rebuild_restores_the_databases_too():
    first = yaml.safe_load((ROOT / 'dr_rebuild.yaml').read_text())[0]['tasks']
    by_name = {t['name']: t for t in first if 'name' in t}
    assert by_name['Discover the stack archives and database dumps (read-only)']['vars']['discover_db_of_stacks'] is True
    facts = by_name['Set the database facts tasks/restore/restore_and_deploy.yaml reads']['ansible.builtin.set_fact']
    assert facts == {'_db_archive_map': '{{ _da_db_map }}', '_db_roles_map': '{{ _da_roles_map }}',
                     '_db_restore_servers': '{{ _da_db_servers }}'}


def test_dr_rebuild_keeps_a_vm_that_is_still_there():
    plays = yaml.safe_load((ROOT / 'dr_rebuild.yaml').read_text())
    block = next(t for t in plays[0]['tasks'] if 'block' in t)['block']
    names = [t['name'] for t in block]
    snap = block[names.index('Keep the disk of a VM that is still there')]
    assert snap['ansible.builtin.include_tasks'] == 'tasks/vm/snapshot_take.yaml'
    assert snap['when'] == '_vm_exists | bool and not ansible_check_mode'
    # named in the alert, since it is deleted by hand
    assert '_dr_snapshot' in block[names.index('Record build detail')]['ansible.builtin.set_fact']['_build_detail']
    # its containers are still before their files and databases are overwritten
    steps = [t['name'] for t in _restore_block(next(p for p in plays if p['name'] == 'Restore and deploy stacks'))]
    assert steps == ['Stop every container of a VM that was there already', 'Run restore-deploy-verify pipeline']


def test_test_backup_restore_logs_and_destroys_on_success_only():
    plays = yaml.safe_load((ROOT / 'test_backup_restore.yaml').read_text())
    report = next(p for p in plays if p['name'] == 'Report results and revert VM')
    names = [t['name'] for t in report['tasks']]
    log = report['tasks'][names.index('Log each app restore to the restores table')]
    assert log['vars']['restore_operation'] == 'backup_restore_test'
    destroy = report['tasks'][names.index('Destroy the test-pool slot after a fully successful run')]
    assert 'not (_any_failed | bool)' in destroy['when']
    assert names.index('Destroy the test-pool slot after a fully successful run') < names.index('Fail if any app restore failed')

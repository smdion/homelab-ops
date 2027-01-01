"""files/semaphore/semaphore_templates_sync.py --apply-descriptions-only (maintain_health CHECK 34).

Runs the script's real main() against a fake Semaphore API on a local HTTP server; no real Semaphore is ever called.
The mode must write ONLY template descriptions: each PUT is the live template exactly as the API returned it with just
`description` replaced, whatever else has drifted, and every other difference must still be reported as drift.
"""

import copy
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('semaphore_templates_sync', ROOT / 'files' / 'semaphore' / 'semaphore_templates_sync.py')
sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync)

PLAYBOOK = 'maintain_example.yaml'
OLD_DESC = 'Example maintenance\nOptional: old_var'
NEW_DESC = 'Example maintenance\nOptional: old_var, new_var'
VAULT_KEY_ID = 7

# A live template as GET /templates/{id} returns it: managed fields in sync with REGISTRY below, plus unmanaged
# fields (survey vars, vault row ids, branch, extra task_params, ...) that no write may lose or change.
LIVE_TEMPLATE = {
    'id': 11, 'project_id': 1, 'name': 'Maintain — Example', 'playbook': PLAYBOOK, 'app': 'ansible', 'type': '',
    'repository_id': 1, 'git_branch': 'main', 'view_id': 3, 'inventory_id': 4, 'environment_id': 5,
    'environment_ids': [5], 'arguments': '["--diff"]', 'description': OLD_DESC, 'suppress_success_alerts': True,
    'allow_override_args_in_task': True, 'allow_override_branch_in_task': True, 'autorun': False,
    'task_params': {'allow_debug': True, 'limit': 'core', 'tags': ['keep-me']},
    'survey_vars': [{'name': 'target', 'title': 'Target', 'type': '', 'required': False}],
    'vaults': [{'id': 99, 'template_id': 11, 'vault_key_id': VAULT_KEY_ID, 'type': 'password'}],
}
REGISTRY = {
    'defaults': {'vault_key': 'ansible-vault'},
    'templates': [{'name': 'Maintain — Example', 'playbook': PLAYBOOK, 'view': 'Maintain', 'inventory': 'main',
                   'environment': 'default', 'arguments': '["--diff"]', 'suppress_success_alerts': True,
                   'allow_debug': True, 'limit': 'core', 'survey': [{'name': 'target', 'title': 'Target'}]}],
}


class FakeSemaphore:
    """Minimal Semaphore project API: serves fixed GET data, records every request, and answers writes with
    `write_status` (200 by default)."""

    def __init__(self, templates, schedules=()):
        self.templates = {t['id']: copy.deepcopy(t) for t in templates}
        self.schedules = list(schedules)
        self.requests = []
        self.write_status = 200
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, payload):
                data = json.dumps(payload).encode() if payload is not None else b''
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _route(self, method):
                n = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                path = self.path.split('/api/project/1', 1)[1]
                fake.requests.append((method, path, body))
                if method != 'GET':
                    return self._send(fake.write_status, {'error': 'boom'} if fake.write_status >= 400 else None)
                static = {
                    '/templates': [{'id': i, 'name': t['name']} for i, t in fake.templates.items()],
                    '/schedules': [s for s in fake.schedules if s.get('repository_id') is None],
                    '/views': [{'id': 3, 'title': 'Maintain'}],
                    '/inventory': [{'id': 4, 'name': 'main'}],
                    '/environment': [{'id': 5, 'name': 'default'}],
                    '/keys': [{'id': VAULT_KEY_ID, 'name': 'ansible-vault'}],
                }
                if path in static:
                    return self._send(200, static[path])
                if path.startswith('/templates/') and path.endswith('/schedules'):   # as the real one: only these
                    tid = int(path.split('/')[2])
                    return self._send(200, [s for s in fake.schedules
                                            if s['template_id'] == tid and s.get('repository_id') is not None])
                if path.startswith('/templates/'):
                    t = fake.templates.get(int(path.rsplit('/', 1)[1]))
                    return self._send(200 if t else 404, t)
                return self._send(404, None)

            def do_GET(self):
                self._route('GET')

            def do_PUT(self):
                self._route('PUT')

            def do_POST(self):
                self._route('POST')

            def do_DELETE(self):
                self._route('DELETE')

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def writes(self):
        return [r for r in self.requests if r[0] != 'GET']

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    """run(templates, registry, *flags, derived=..., write_status=...) -> (exit code, JSON result, fake API)."""
    servers = []
    monkeypatch.setenv('SEMAPHORE_TOKEN', 'test-token')

    def _run(templates, registry=REGISTRY, *flags, derived=None, write_status=200, schedules=()):
        fake = FakeSemaphore(templates, schedules)
        fake.write_status = write_status
        servers.append(fake)
        desired = tmp_path / 'desired.json'
        desired.write_text(json.dumps(registry))
        monkeypatch.setattr(sync, 'derive_descriptions',
                            lambda _root: {PLAYBOOK: NEW_DESC} if derived is None else derived)
        monkeypatch.setattr('sys.argv', ['semaphore_templates_sync.py', '--url', fake.url,
                                         '--desired', str(desired), *flags])
        rc = sync.main()
        out = capsys.readouterr()
        return rc, json.loads(out.out), fake, out.err

    yield _run
    for s in servers:
        s.close()


def test_description_only_drift_is_written_as_the_live_object_with_only_the_description_changed(run):
    rc, res, fake, err = run([LIVE_TEMPLATE], REGISTRY, '--apply-descriptions-only')

    assert fake.writes() == [('PUT', '/templates/11', {**LIVE_TEMPLATE, 'description': NEW_DESC})]
    body = fake.writes()[0][2]
    assert {k for k in LIVE_TEMPLATE if body[k] != LIVE_TEMPLATE[k]} == {'description'}
    assert set(body) == set(LIVE_TEMPLATE)
    # nothing alert-worthy is left: no drift, no findings, exit 0
    assert rc == 0
    assert res['drift'] is False
    assert res['descriptions_synced'] == ['Maintain — Example']
    assert res['errors'] == []
    assert all(not v for v in res['details'].values())
    assert 'synced 1 description(s)' in err


def test_mixed_drift_writes_only_the_description_and_still_reports_the_arguments(run):
    registry = copy.deepcopy(REGISTRY)
    registry['templates'][0]['arguments'] = '["--check"]'  # registry wants other arguments than live has

    rc, res, fake, _ = run([LIVE_TEMPLATE], registry, '--apply-descriptions-only')

    # the write keeps the LIVE arguments: only the description changes
    assert fake.writes() == [('PUT', '/templates/11', {**LIVE_TEMPLATE, 'description': NEW_DESC})]
    assert fake.writes()[0][2]['arguments'] == '["--diff"]'
    assert res['descriptions_synced'] == ['Maintain — Example']
    assert res['drift'] is True
    assert res['details']['changed'] == ['Maintain — Example (arguments)']
    assert rc == 2


def test_other_drift_alone_is_never_written(run):
    registry = copy.deepcopy(REGISTRY)
    registry['templates'][0]['limit'] = 'all'
    registry['templates'].append(dict(registry['templates'][0], name='Missing — Template'))
    extra = dict(LIVE_TEMPLATE, id=12, name='Hand — Made')

    rc, res, fake, _ = run([LIVE_TEMPLATE, extra], registry, '--apply-descriptions-only',
                           derived={PLAYBOOK: OLD_DESC})

    assert fake.writes() == []
    assert rc == 2
    assert res['details']['changed'] == ['Maintain — Example (limit)']
    assert res['details']['missing'] == ['Missing — Template']
    assert res['details']['extra'] == ['Hand — Made']


def test_no_drift_writes_nothing(run):
    rc, res, fake, _ = run([LIVE_TEMPLATE], REGISTRY, '--apply-descriptions-only', derived={PLAYBOOK: OLD_DESC})

    assert fake.writes() == []
    assert rc == 0
    assert res['drift'] is False
    assert res['descriptions_synced'] == []


def test_api_error_on_the_description_write_is_reported_not_swallowed(run):
    rc, res, fake, err = run([LIVE_TEMPLATE], REGISTRY, '--apply-descriptions-only', write_status=500)

    assert [r[:2] for r in fake.writes()] == [('PUT', '/templates/11')]
    assert rc == 1
    assert res['descriptions_synced'] == []
    assert len(res['errors']) == 1 and res['errors'][0].startswith('description Maintain — Example: HTTP 500')
    # the unsynced description is still drift
    assert res['drift'] is True
    assert res['details']['changed'] == ['Maintain — Example (description)']
    assert 'ERROR description Maintain — Example: HTTP 500' in err


def test_unreachable_api_on_the_description_write_is_reported(monkeypatch):
    class DownApi:
        def call(self, method, path, body=None):
            raise OSError('connection refused')

    updates = [{'name': 'T', 'id': 1, 'diff': {'description': ('a', 'b')}, 'want': {}}]
    synced, errors, remaining = sync.apply_descriptions(DownApi(), updates, {'T': {'id': 1, 'description': 'a'}})

    assert synced == []
    assert errors == ['description T: HTTP None connection refused']
    assert remaining == updates


def test_duplicate_live_names_are_not_written(run):
    twin = dict(LIVE_TEMPLATE, id=12)

    rc, res, fake, _ = run([LIVE_TEMPLATE, twin], REGISTRY, '--apply-descriptions-only')

    assert fake.writes() == []
    assert res['details']['duplicates'] == ['Maintain — Example']
    assert rc == 2


def test_report_mode_is_unchanged_and_writes_nothing(run):
    rc, res, fake, _ = run([LIVE_TEMPLATE], REGISTRY)

    assert fake.writes() == []
    assert rc == 2
    assert res['descriptions_synced'] == []
    assert res['details']['changed'] == ['Maintain — Example (description)']


def test_description_body_does_not_alias_the_live_template():
    live = copy.deepcopy(LIVE_TEMPLATE)
    body = sync.description_body(live, NEW_DESC)
    body['task_params']['limit'] = 'changed'

    assert live == LIVE_TEMPLATE
    assert sync.description_body(live, None)['description'] == ''


@pytest.mark.parametrize('other', ['--apply', '--prune'])
def test_mode_cannot_be_combined_with_apply_or_prune(run, other):
    with pytest.raises(SystemExit) as e:
        run([LIVE_TEMPLATE], REGISTRY, '--apply-descriptions-only', other)
    assert e.value.code == 2


# ── schedules: registry pauses (active: false + paused_reason) ────────────────
# A pause that live matches is informational (not drift). Any mismatch, in either direction, is drift and --apply
# writes the registry state; cron/name mismatches and missing/extra schedules stay drift as before.

TID = {'Maintain — Example': 11}
PAUSED_REG = [{'name': 'Maintain — Example', 'schedule': [
    {'cron': '0 1 * * 0', 'name': 'Sun', 'active': False, 'paused_reason': 'owner pause'}]}]
ACTIVE_REG = [{'name': 'Maintain — Example', 'schedule': [{'cron': '0 1 * * 0', 'name': 'Sun'}]}]


def _live(active, cron='0 1 * * 0', name='Sun'):
    return [{'id': 5, 'template_id': 11, 'cron_format': cron, 'name': name, 'active': active}]


def test_paused_in_registry_and_inactive_live_is_not_drift():
    sp = sync.plan_schedules(PAUSED_REG, _live(False), TID)
    assert (sp['creates'], sp['updates'], sp['extras']) == ([], [], [])
    assert sp['paused'] == [{'template': 'Maintain — Example', 'cron': '0 1 * * 0', 'reason': 'owner pause'}]


def test_paused_in_registry_but_active_live_is_drift_to_inactive():
    sp = sync.plan_schedules(PAUSED_REG, _live(True), TID)
    assert [(u['diff'], u['active']) for u in sp['updates']] == [({'active': (True, False)}, False)]
    assert sp['paused'] == []


def test_active_in_registry_but_off_live_is_drift_to_active():
    sp = sync.plan_schedules(ACTIVE_REG, _live(False), TID)
    assert [(u['diff'], u['active']) for u in sp['updates']] == [({'active': (False, True)}, True)]
    assert sp['paused'] == []


def test_active_in_sync_is_neither_drift_nor_paused():
    sp = sync.plan_schedules(ACTIVE_REG, _live(True), TID)
    assert (sp['creates'], sp['updates'], sp['extras'], sp['paused']) == ([], [], [], [])


def test_paused_schedule_still_flags_cron_name_missing_and_extra():
    renamed = sync.plan_schedules(PAUSED_REG, _live(False, name='Old'), TID)
    assert [u['diff'] for u in renamed['updates']] == [{'name': ('Old', 'Sun')}]
    moved = sync.plan_schedules(PAUSED_REG, _live(False, cron='0 2 * * 0'), TID)
    # a changed cron is an in-place update (still drift), never a create beside an extra
    assert [(u['diff'], u['active']) for u in moved['updates']] == [({'cron': ('0 2 * * 0', '0 1 * * 0')}, False)]
    assert (moved['creates'], moved['extras']) == ([], [])
    missing = sync.plan_schedules(PAUSED_REG, [], TID)
    assert [(c['cron'], c['active']) for c in missing['creates']] == [('0 1 * * 0', False)]


def _with_schedule(sched):
    reg = copy.deepcopy(REGISTRY)
    reg['templates'][0]['schedule'] = sched
    return reg


def test_report_lists_a_matching_pause_without_drift(run):
    reg = _with_schedule(PAUSED_REG[0]['schedule'])
    rc, res, fake, err = run([LIVE_TEMPLATE], reg, derived={PLAYBOOK: OLD_DESC}, schedules=_live(False))
    assert (rc, res['drift']) == (0, False)
    assert res['details']['schedules_paused'] == ['Maintain — Example @ 0 1 * * 0']
    assert res['details']['schedules_changed'] == []
    assert 'PAUSED  Maintain — Example @ 0 1 * * 0' in err
    assert fake.writes() == []


@pytest.mark.parametrize('sched,live_active,want_active', [
    (PAUSED_REG[0]['schedule'], True, False),   # paused in git, active live: drift, apply turns it off
    (ACTIVE_REG[0]['schedule'], False, True),   # active in git, off live: drift, apply turns it on
])
def test_active_mismatch_is_drift_and_apply_writes_the_registry_state(run, sched, live_active, want_active):
    reg = _with_schedule(sched)
    rc, res, fake, _ = run([LIVE_TEMPLATE], reg, derived={PLAYBOOK: OLD_DESC}, schedules=_live(live_active))
    assert (rc, res['drift']) == (2, True)
    assert res['details']['schedules_changed'] == ['Maintain — Example @ 0 1 * * 0 (active)']
    rc, res, fake, _ = run([LIVE_TEMPLATE], reg, '--apply', derived={PLAYBOOK: OLD_DESC}, schedules=_live(live_active))
    puts = [b for m, p, b in fake.writes() if m == 'PUT' and p == '/schedules/5']
    assert [b['active'] for b in puts] == [want_active]


def test_apply_creates_a_missing_paused_schedule_inactive(run):
    reg = _with_schedule(PAUSED_REG[0]['schedule'])
    rc, res, fake, _ = run([LIVE_TEMPLATE], reg, '--apply', derived={PLAYBOOK: OLD_DESC}, schedules=[])
    posts = [b for m, p, b in fake.writes() if m == 'POST' and p == '/schedules']
    assert [(b['cron_format'], b['active']) for b in posts] == [('0 1 * * 0', False)]


# ── on_commit: the schedule only looks for a new commit (a schedule with a repository in Semaphore) ──

ON_COMMIT = {'cron': '0 1 * * 0', 'name': 'Sun', 'on_commit': True}


def test_a_new_schedule_waits_for_a_commit_only_when_the_registry_says_so(run):
    for sched, repository in ((ON_COMMIT, 1), (ACTIVE_REG[0]['schedule'][0], None)):
        _, _, fake, _ = run([LIVE_TEMPLATE], _with_schedule([sched]), '--apply', derived={PLAYBOOK: OLD_DESC})
        assert [b['repository_id'] for m, p, b in fake.writes() if (m, p) == ('POST', '/schedules')] == [repository]


@pytest.mark.parametrize('sched, live_repository, wanted', [
    (ON_COMMIT, None, 1), (ACTIVE_REG[0]['schedule'][0], 1, None)])
def test_waiting_for_a_commit_is_switched_on_and_off_in_place(run, sched, live_repository, wanted):
    live = [dict(_live(True)[0], repository_id=live_repository)]
    rc, res, _, _ = run([LIVE_TEMPLATE], _with_schedule([sched]), derived={PLAYBOOK: OLD_DESC}, schedules=live)
    assert (rc, res['details']['schedules_changed']) == (2, ['Maintain — Example @ 0 1 * * 0 (on_commit)'])
    _, _, fake, _ = run([LIVE_TEMPLATE], _with_schedule([sched]), '--apply', derived={PLAYBOOK: OLD_DESC}, schedules=live)
    assert [b['repository_id'] for m, p, b in fake.writes() if p == '/schedules/5'] == [wanted]


def test_a_live_commit_schedule_is_found_and_not_made_again(run):
    """The project's schedule list leaves it out: each run made one more, which started the next run (2026-12-30)."""
    live = [dict(_live(True)[0], repository_id=1)]
    rc, res, fake, _ = run([LIVE_TEMPLATE], _with_schedule([ON_COMMIT]), '--apply', derived={PLAYBOOK: OLD_DESC},
                           schedules=live)
    assert (rc, fake.writes(), res['details']['schedules_missing']) == (0, [], [])
    extra = live + [dict(live[0], id=6), dict(live[0], id=7)]
    rc, res, fake, _ = run([LIVE_TEMPLATE], _with_schedule([ON_COMMIT]), '--apply', derived={PLAYBOOK: OLD_DESC},
                           schedules=extra)
    assert fake.writes() == [] and len(res['details']['schedules_extra']) == 2


def test_a_matching_commit_schedule_is_not_drift():
    live = [dict(_live(True)[0], repository_id=1)]
    sp = sync.plan_schedules([dict(ACTIVE_REG[0], schedule=[ON_COMMIT])], live, TID)
    assert (sp['creates'], sp['updates'], sp['extras']) == ([], [], [])


# ── in-place schedule updates: a changed cron/name rewrites the live schedule ──
# (before, a changed cron created a second schedule and left the old one for a prune run: #204, 2026-12-23)

def test_cron_change_updates_in_place_no_create_no_delete(run):
    reg = _with_schedule([{'cron': '0 6 * * 1', 'name': 'Sun'}])
    rc, res, fake, err = run([LIVE_TEMPLATE], reg, derived={PLAYBOOK: OLD_DESC}, schedules=_live(True))
    assert (rc, res['drift']) == (2, True)
    assert res['details']['schedules_changed'] == ['Maintain — Example @ 0 6 * * 1 (cron)']
    assert (res['details']['schedules_missing'], res['details']['schedules_extra']) == ([], [])
    assert "cron: '0 1 * * 0' -> '0 6 * * 1'" in err
    rc, res, fake, _ = run([LIVE_TEMPLATE], reg, '--apply', '--prune', derived={PLAYBOOK: OLD_DESC},
                           schedules=_live(True))
    w = fake.writes()
    assert [(m, p) for m, p, b in w if 'schedules' in p] == [('PUT', '/schedules/5')]
    assert [(b['cron_format'], b['name'], b['active']) for m, p, b in w if p == '/schedules/5'] == [
        ('0 6 * * 1', 'Sun', True)]


def test_name_change_updates_in_place():
    sp = sync.plan_schedules(ACTIVE_REG, _live(True, name='Old name'), TID)
    assert [(u['id'], u['diff']) for u in sp['updates']] == [(5, {'name': ('Old name', 'Sun')})]
    assert (sp['creates'], sp['extras']) == ([], [])


def test_two_schedules_only_the_changed_one_is_updated():
    reg = [{'name': 'Maintain — Example', 'schedule': [
        {'cron': '0 1 * * 0', 'name': 'Sun'}, {'cron': '0 7 * * 3', 'name': 'Wed'}]}]
    live = [{'id': 5, 'template_id': 11, 'cron_format': '0 1 * * 0', 'name': 'Sun', 'active': True},
            {'id': 6, 'template_id': 11, 'cron_format': '0 4 * * 3', 'name': 'Wed', 'active': True}]
    sp = sync.plan_schedules(reg, live, TID)
    assert [(u['id'], u['diff']) for u in sp['updates']] == [(6, {'cron': ('0 4 * * 3', '0 7 * * 3')})]
    assert (sp['creates'], sp['extras']) == ([], [])


def test_name_match_wins_over_position_for_leftovers():
    reg = [{'name': 'Maintain — Example', 'schedule': [
        {'cron': '0 2 * * 0', 'name': 'B'}, {'cron': '0 3 * * 0', 'name': 'A'}]}]
    live = [{'id': 5, 'template_id': 11, 'cron_format': '0 8 * * 0', 'name': 'A', 'active': True},
            {'id': 6, 'template_id': 11, 'cron_format': '0 9 * * 0', 'name': 'B', 'active': True}]
    sp = sync.plan_schedules(reg, live, TID)
    assert sorted((u['id'], u['cron']) for u in sp['updates']) == [(5, '0 3 * * 0'), (6, '0 2 * * 0')]


def test_count_changes_still_create_or_extra():
    more = [{'name': 'Maintain — Example', 'schedule': [
        {'cron': '0 1 * * 0', 'name': 'Sun'}, {'cron': '0 7 * * 3', 'name': 'Wed'}]}]
    sp = sync.plan_schedules(more, _live(True), TID)
    assert ([c['cron'] for c in sp['creates']], sp['updates'], sp['extras']) == (['0 7 * * 3'], [], [])
    fewer = sync.plan_schedules(ACTIVE_REG, _live(True) + [
        {'id': 6, 'template_id': 11, 'cron_format': '0 4 * * 3', 'name': 'Wed', 'active': True}], TID)
    assert ([x['id'] for x in fewer['extras']], fewer['creates'], fewer['updates']) == ([6], [], [])


def test_paused_schedule_changing_cron_stays_paused(run):
    reg = _with_schedule([{'cron': '0 6 * * 1', 'name': 'Sun', 'active': False, 'paused_reason': 'owner pause'}])
    rc, res, fake, _ = run([LIVE_TEMPLATE], reg, '--apply', derived={PLAYBOOK: OLD_DESC}, schedules=_live(False))
    puts = [b for m, p, b in fake.writes() if m == 'PUT' and p == '/schedules/5']
    assert [(b['cron_format'], b['active']) for b in puts] == [('0 6 * * 1', False)]
    assert [r for r in fake.writes() if r[1] == '/schedules' or r[0] == 'DELETE'] == []


# ── B3: schedule-delete floor (LR-S5) and JSON on every error (LR-S6) ─────────

def _deletes(fake):
    return [r for r in fake.writes() if r[0] == 'DELETE']


def test_empty_schedule_render_makes_zero_delete_calls(run):
    """A render that lost every schedule (all live schedules look EXTRA) must delete nothing, and say so."""
    live = [{'id': 40 + i, 'template_id': 11, 'cron_format': f'0 {i} * * *', 'name': f'n{i}', 'active': True}
            for i in range(12)]
    rc, res, fake, err = run([LIVE_TEMPLATE], REGISTRY, '--apply', '--prune', derived={PLAYBOOK: OLD_DESC},
                             schedules=live)
    assert _deletes(fake) == []
    assert rc == 1
    assert len([e for e in res['errors'] if e.startswith('schedule delete refused')]) == 12
    assert 'below the floor' in err


def test_schedule_floor_counts_the_whole_registry(monkeypatch):
    extras = [{'id': 1, 'template': 'A', 'cron': '0 1 * * *'}]
    small = [{'name': 'A', 'schedule': [{'cron': '0 2 * * *'}]}]
    deletable, refused = sync.schedule_deletes(small, extras, min_schedules=10)
    assert deletable == [] and 'below the floor of 10' in refused[0][1]
    deletable, refused = sync.schedule_deletes(small, extras, min_schedules=1)
    assert deletable == extras and refused == []


def test_never_deletes_every_schedule_of_a_template_without_schedule_key():
    big = [{'name': f'T{i}', 'schedule': [{'cron': f'0 {i} * * *'}]} for i in range(12)]
    extras = [{'id': 9, 'template': 'Lost', 'cron': '0 3 * * *'}]
    lost = big + [{'name': 'Lost'}]                      # the schedule key vanished from the render
    deletable, refused = sync.schedule_deletes(lost, extras)
    assert deletable == [] and 'every schedule' in refused[0][1]
    explicit = big + [{'name': 'Lost', 'schedule': []}]  # `schedule: []` = deliberately none: deletable
    deletable, refused = sync.schedule_deletes(explicit, extras)
    assert deletable == extras and refused == []


def test_extra_beside_a_wanted_schedule_is_deleted_above_the_floor(run, monkeypatch):
    monkeypatch.setattr(sync, 'MIN_SCHEDULES', 1)
    monkeypatch.setattr(sync, 'MIN_TEMPLATES', 1)  # the one-template test registry is under the template floor
    reg = _with_schedule(ACTIVE_REG[0]['schedule'])
    live = _live(True) + [{'id': 6, 'template_id': 11, 'cron_format': '0 5 * * *', 'name': 'old', 'active': True}]
    rc, res, fake, _ = run([LIVE_TEMPLATE], reg, '--apply', '--prune', derived={PLAYBOOK: OLD_DESC}, schedules=live)
    assert _deletes(fake) == [('DELETE', '/schedules/6', None)]
    assert rc == 0 and res['errors'] == []


def test_paused_schedule_is_never_deleted_by_prune(run, monkeypatch):
    monkeypatch.setattr(sync, 'MIN_SCHEDULES', 1)
    monkeypatch.setattr(sync, 'MIN_TEMPLATES', 1)
    reg = _with_schedule(PAUSED_REG[0]['schedule'])
    rc, res, fake, _ = run([LIVE_TEMPLATE], reg, '--apply', '--prune', derived={PLAYBOOK: OLD_DESC},
                           schedules=_live(False))
    assert fake.writes() == []
    assert (rc, res['details']['schedules_paused']) == (0, ['Maintain — Example @ 0 1 * * 0'])


def test_mid_apply_error_prints_json_and_exits_1(run, monkeypatch):
    """A crash part-way through --apply (here: the template list re-read fails) still ends in the JSON + exit 1."""
    reg = _with_schedule(ACTIVE_REG[0]['schedule'])
    real_call = sync.Api.call

    def flaky(self, method, path, body=None):
        if method == 'GET' and path == '/templates' and getattr(self, '_listed', False):
            raise OSError('connection reset')
        if method == 'GET' and path == '/templates':
            self._listed = True
        return real_call(self, method, path, body)

    monkeypatch.setattr(sync.Api, 'call', flaky)
    rc, res, fake, err = run([LIVE_TEMPLATE], reg, '--apply', derived={PLAYBOOK: OLD_DESC}, schedules=[])
    assert rc == 1
    assert any(e.startswith('apply aborted: OSError: connection reset') for e in res['errors'])
    assert set(res['details']) >= {'missing', 'changed', 'extra', 'schedules_paused'}
    assert 'ERROR apply aborted' in err


# ── the form of a template (survey) ─────────────────────────────────────────────────────────────────────────────

FORM = [{'name': 'vm_name', 'title': 'VM', 'type': 'enum', 'required': True, 'values': ['core', 'apps']},
        {'name': 'hosts_variable', 'title': 'What', 'type': 'enum', 'default': 'amp',
         'values': [{'name': 'A game server', 'value': 'amp'}]},
        {'name': 'confirm', 'title': 'Confirm', 'description': 'Type it again'}]


def test_apply_writes_the_form_and_semaphores_answer_is_then_in_sync(run):
    reg = copy.deepcopy(REGISTRY)
    reg['templates'][0]['survey'] = FORM
    rc, res, fake, _ = run([LIVE_TEMPLATE], reg, derived={PLAYBOOK: OLD_DESC})
    assert (rc, res['details']['changed']) == (2, ['Maintain — Example (survey)']) and fake.writes() == []

    rc, res, fake, _ = run([LIVE_TEMPLATE], reg, '--apply', derived={PLAYBOOK: OLD_DESC})
    body = fake.writes()[0][2]
    assert rc == 0 and body['survey_vars'] == [
        {'name': 'vm_name', 'title': 'VM', 'type': 'enum', 'required': True,
         'values': [{'name': 'core', 'value': 'core'}, {'name': 'apps', 'value': 'apps'}]},
        {'name': 'hosts_variable', 'title': 'What', 'type': 'enum', 'required': False, 'default_value': 'amp',
         'values': [{'name': 'A game server', 'value': 'amp'}]},
        {'name': 'confirm', 'title': 'Confirm', 'required': False, 'description': 'Type it again'}]
    # Semaphore gives the form back without the empty fields
    live = dict(LIVE_TEMPLATE, survey_vars=[{k: v for k, v in f.items() if v} for f in body['survey_vars']])
    assert run([live], reg, derived={PLAYBOOK: OLD_DESC})[1]['drift'] is False


@pytest.mark.parametrize('live', [None, []])
def test_no_form_on_either_side_is_not_drift(run, live):
    reg = copy.deepcopy(REGISTRY)
    del reg['templates'][0]['survey']
    assert run([dict(LIVE_TEMPLATE, survey_vars=live)], reg, derived={PLAYBOOK: OLD_DESC})[1]['drift'] is False
    # a form made by hand in Semaphore is taken out
    fake = run([LIVE_TEMPLATE], reg, '--apply', derived={PLAYBOOK: OLD_DESC})[2]
    assert fake.writes()[0][2]['survey_vars'] == []


@pytest.mark.parametrize('own', [None, [{'name': 'target', 'title': 'Target'}]])
def test_the_fields_in_the_defaults_end_every_form(run, own):
    reg = copy.deepcopy(REGISTRY)
    reg['templates'][0]['survey'] = own
    reg['defaults']['survey'] = [{'name': 'dry_run', 'title': 'Dry run', 'type': 'enum', 'values': ['no', 'yes'], 'default': 'no'}]
    live = dict(LIVE_TEMPLATE, survey_vars=LIVE_TEMPLATE['survey_vars'] if own else [])
    rc, res, _, _ = run([live], reg, derived={PLAYBOOK: OLD_DESC})
    assert (rc, res['details']['changed']) == (2, ['Maintain — Example (survey)'])   # a job without the field is drift
    form = run([live], reg, '--apply', derived={PLAYBOOK: OLD_DESC})[2].writes()[0][2]['survey_vars']
    assert [f['name'] for f in form] == (['target'] if own else []) + ['dry_run']
    assert form[-1]['default_value'] == 'no' and [v['value'] for v in form[-1]['values']] == ['no', 'yes']


def _renamed():
    reg = copy.deepcopy(REGISTRY)
    reg['templates'][0].update(name='Maintain — Better', renamed_from='Maintain — Example',
                               schedule=[{'cron': '0 1 * * 0', 'name': 'Sun'}])
    return reg


def test_a_rename_keeps_the_template_and_its_schedule(run, monkeypatch):
    monkeypatch.setattr(sync, 'MIN_TEMPLATES', 1)   # the test registry has one: a real prune, not a refused one
    sched = [{'id': 21, 'template_id': 11, 'cron_format': '0 1 * * 0', 'name': 'Sun', 'active': True}]
    same = {PLAYBOOK: OLD_DESC}
    rc, res, fake, _ = run([LIVE_TEMPLATE], _renamed(), derived=same, schedules=sched)
    assert (rc, res['details']['changed'], fake.writes()) == (2, ['Maintain — Better (name)'], [])
    assert res['details']['missing'] == res['details']['extra'] == []
    assert res['counts']['sched_creates'] == res['counts']['sched_extras'] == 0

    # also with --prune: one write, to the same template, with only the name changed
    rc, _, fake, _ = run([LIVE_TEMPLATE], _renamed(), '--apply', '--prune', derived=same, schedules=sched)
    (method, path, body), = fake.writes()
    assert (rc, method, path, body['name']) == (0, 'PUT', '/templates/11', 'Maintain — Better')
    assert body['playbook'] == PLAYBOOK and body['task_params'] == LIVE_TEMPLATE['task_params']

    # once it is live, the leftover renamed_from does nothing
    live = dict(LIVE_TEMPLATE, name='Maintain — Better')
    assert run([live], _renamed(), derived=same, schedules=sched)[1]['drift'] is False


def test_a_rename_never_takes_over_a_second_template(run):
    """Both names live: the new one is the template, the old one is an extra."""
    both = [LIVE_TEMPLATE, dict(LIVE_TEMPLATE, id=12, name='Maintain — Better')]
    res = run(both, _renamed(), derived={PLAYBOOK: OLD_DESC})[1]
    assert res['details']['extra'] == ['Maintain — Example'] and res['details']['changed'] == []


def test_early_error_prints_the_full_json_shape(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('SEMAPHORE_TOKEN', 't')
    monkeypatch.setattr('sys.argv', ['semaphore_templates_sync.py', '--url', 'http://127.0.0.1:9',
                                     '--desired', str(tmp_path / 'missing.json')])
    rc = sync.main()
    out = capsys.readouterr()
    res = json.loads(out.out)
    assert rc == 1 and res['errors'] and res['drift'] is False
    assert set(res['details']) == set(sync.empty_result()['details'])
    assert 'ERROR: cannot read the registry' in out.err

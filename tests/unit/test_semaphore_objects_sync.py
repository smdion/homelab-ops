"""files/semaphore/semaphore_templates_sync.py project objects (plan PR 21): views, inventories, environments, keys, repository.

Report-first: every run compares the registry objects with live and reports drift; only --apply-objects writes, and
then only views, inventories and environments, in place, never a delete, never a key, the repository or a secret.
Runs the real main() against a fake Semaphore API on a local HTTP server; no real Semaphore is ever called.
"""

import copy
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('semaphore_templates_sync', ROOT / 'files' / 'semaphore' / 'semaphore_templates_sync.py')
sync = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sync)

PLAYBOOK = 'maintain_example.yaml'
DESC = 'Example maintenance'
LIVE_TEMPLATE = {
    'id': 11, 'project_id': 1, 'name': 'Maintain — Example', 'playbook': PLAYBOOK, 'app': 'ansible', 'type': '',
    'repository_id': 1, 'view_id': 3, 'inventory_id': 4, 'environment_id': 5, 'environment_ids': [5],
    'arguments': None, 'description': DESC, 'suppress_success_alerts': False,
    'allow_override_args_in_task': True, 'allow_override_branch_in_task': True, 'task_params': {},
    'vaults': [{'id': 99, 'template_id': 11, 'vault_key_id': 7, 'type': 'password'}],
}
LIVE = {
    '/keys': [{'id': 7, 'name': 'ansible-vault', 'type': 'login_password', 'project_id': 1},
              {'id': 8, 'name': 'ansible', 'type': 'ssh', 'project_id': 1}],
    '/repositories': [{'id': 1, 'name': 'Repo', 'project_id': 1, 'git_url': 'https://example.invalid/repo',
                       'git_branch': 'main', 'ssh_key_id': 8}],
    '/views': [{'id': 3, 'title': 'Maintain', 'project_id': 1, 'position': 0}],
    '/inventory': [{'id': 4, 'name': 'main', 'project_id': 1, 'type': 'file', 'inventory': 'inventory.yaml',
                    'ssh_key_id': 8, 'become_key_id': None, 'repository_id': 1, 'template_id': None}],
    '/environment': [{'id': 5, 'name': 'default', 'project_id': 1, 'password': None, 'env': '{}',
                      'json': '{"hosts_variable": "x", "config_file": "x"}'}],
}
OBJECTS = {
    'keys': [{'name': 'ansible-vault', 'type': 'login_password'}, {'name': 'ansible', 'type': 'ssh'}],
    'repositories': [{'name': 'Repo', 'git_url': 'https://example.invalid/repo', 'git_branch': 'main',
                      'ssh_key': 'ansible'}],
    'views': [{'title': 'Maintain', 'position': 0}],
    'inventories': [{'name': 'main', 'type': 'file', 'inventory': 'inventory.yaml', 'ssh_key': 'ansible',
                     'repository': 'Repo'}],
    'environments': [{'name': 'default', 'json': {'config_file': 'x', 'hosts_variable': 'x'}}],
}


def registry(objects=None):
    return {'defaults': {'vault_key': 'ansible-vault'},
            'templates': [{'name': 'Maintain — Example', 'playbook': PLAYBOOK, 'view': 'Maintain',
                           'inventory': 'main', 'environment': 'default'}],
            'objects': copy.deepcopy(OBJECTS if objects is None else objects)}


class FakeSemaphore:
    """Serves LIVE (or an override) plus one template; records every request; writes answer 200 (or write_status)."""

    def __init__(self, live):
        self.live = copy.deepcopy(live)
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
                    return self._send(fake.write_status, {'id': 100} if fake.write_status < 400 else {'error': 'x'})
                static = {'/templates': [{'id': 11, 'name': LIVE_TEMPLATE['name']}], '/schedules': [],
                          '/templates/11/schedules': [], **fake.live}
                if path in static:
                    return self._send(200, static[path])
                if path == '/templates/11':
                    return self._send(200, LIVE_TEMPLATE)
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
    servers = []
    monkeypatch.setenv('SEMAPHORE_TOKEN', 'test-token')

    def _run(reg=None, *flags, live=None, write_status=200):
        fake = FakeSemaphore(LIVE if live is None else live)
        fake.write_status = write_status
        servers.append(fake)
        desired = tmp_path / 'desired.json'
        desired.write_text(json.dumps(registry() if reg is None else reg))
        monkeypatch.setattr(sync, 'derive_descriptions', lambda _root: {PLAYBOOK: DESC})
        monkeypatch.setattr('sys.argv', ['semaphore_templates_sync.py', '--url', fake.url, '--desired', str(desired),
                                         *flags])
        rc = sync.main()
        out = capsys.readouterr()
        return rc, json.loads(out.out), fake, out.err

    yield _run
    for s in servers:
        s.close()


def _live_with(path, **changes):
    live = copy.deepcopy(LIVE)
    live[path][0].update(changes)
    return live


# ── report mode ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_in_sync_is_no_drift_and_no_writes(run):
    rc, res, fake, err = run()
    assert rc == 0 and res['drift'] is False and fake.writes() == []
    assert res['counts']['obj_updates'] == res['counts']['obj_creates'] == res['counts']['obj_extras'] == 0
    assert 'objects: 2 keys, 1 repositories, 1 views, 1 inventories, 1 environments' in err


@pytest.mark.parametrize('path,changes,label', [
    ('/views', {'position': 4}, 'view Maintain (position)'),
    ('/inventory', {'ssh_key_id': 7}, 'inventory main (ssh_key)'),
    ('/environment', {'json': '{"hosts_variable": "y", "config_file": "x"}'}, 'environment default (json)'),
    ('/environment', {'env': '{"A": "1"}'}, 'environment default (env)'),
    ('/keys', {'type': 'ssh'}, 'key ansible-vault (type)'),
    ('/repositories', {'git_branch': 'dev'}, 'repository Repo (git_branch)'),
])
def test_each_kind_reports_a_changed_field_and_writes_nothing(run, path, changes, label):
    rc, res, fake, _ = run(live=_live_with(path, **changes))
    assert rc == 2 and res['drift'] is True and fake.writes() == []
    assert res['details']['objects_changed'] == [label]


def test_missing_and_extra_objects_are_reported(run):
    live = copy.deepcopy(LIVE)
    live['/views'].append({'id': 9, 'title': 'Handmade', 'project_id': 1, 'position': 9})
    objs = copy.deepcopy(OBJECTS)
    objs['environments'].append({'name': 'new_env', 'json': {}})
    rc, res, fake, err = run(registry(objs), live=live)
    assert rc == 2 and fake.writes() == []
    assert res['details']['objects_missing'] == ['environment new_env']
    assert res['details']['objects_extra'] == ['view Handmade']
    assert 'OBJ-EXTRA  view Handmade' in err


def test_json_compares_as_data_not_text(run):
    """Live stores JSON text; whitespace and key order are not drift ('ubuntu_os' is stored without spaces)."""
    rc, res, _, _ = run(live=_live_with('/environment', json='{"config_file":"x","hosts_variable":"x"}', env=''))
    assert rc == 0 and res['drift'] is False


def test_an_environment_password_is_reported_as_a_boolean_never_its_value(run):
    rc, res, fake, err = run(live=_live_with('/environment', password='s3cret-value'))
    assert rc == 2 and res['details']['objects_changed'] == ['environment default (password)']
    assert 's3cret-value' not in err and 's3cret-value' not in json.dumps(res)
    assert "password: set -> none" in err


def test_a_section_absent_from_the_registry_is_not_managed(run):
    objs = {k: v for k, v in OBJECTS.items() if k != 'environments'}
    live = copy.deepcopy(LIVE)
    live['/environment'].append({'id': 6, 'name': 'other', 'json': '{}', 'env': '{}'})
    rc, res, _, _ = run(registry(objs), live=live)
    assert rc == 0 and res['drift'] is False


def test_registry_without_objects_keeps_the_old_behaviour(run):
    reg = registry()
    del reg['objects']
    rc, res, fake, _ = run(reg)
    assert rc == 0 and res['drift'] is False
    assert not any(p == '/repositories' for _, p, _ in fake.requests)


def test_report_mode_with_apply_never_writes_objects(run):
    """--apply (templates) alone must not change an object: objects need --apply-objects."""
    rc, res, fake, _ = run(None, '--apply', live=_live_with('/views', position=4))
    assert [w for w in fake.writes() if not w[1].startswith('/templates')] == []


# ── --apply-objects ──────────────────────────────────────────────────────────────────────────────────────────────

def test_apply_objects_fixes_in_place_keeping_unmanaged_fields(run):
    live = _live_with('/inventory', ssh_key_id=7)
    rc, res, fake, _ = run(None, '--apply-objects', live=live)
    assert fake.writes() == [('PUT', '/inventory/4', {**live['/inventory'][0], 'ssh_key_id': 8, 'name': 'main'})]
    assert res['objects_applied'] == ['inventory main'] and res['errors'] == []


def test_apply_objects_writes_environment_json_as_text(run):
    live = _live_with('/environment', json='{"hosts_variable": "y", "config_file": "x"}')
    rc, res, fake, _ = run(None, '--apply-objects', live=live)
    (m, p, body), = fake.writes()
    assert (m, p) == ('PUT', '/environment/5')
    assert json.loads(body['json']) == {'hosts_variable': 'x', 'config_file': 'x'}


def test_apply_objects_creates_missing_view_and_environment(run):
    objs = copy.deepcopy(OBJECTS)
    objs['views'].append({'title': 'Setup', 'position': 8})
    objs['environments'].append({'name': 'new_env', 'json': {'hosts_variable': 'z'}})
    rc, res, fake, _ = run(registry(objs), '--apply-objects')
    assert fake.writes() == [
        ('POST', '/views', {'title': 'Setup', 'position': 8, 'project_id': 1}),
        ('POST', '/environment', {'json': '{"hosts_variable": "z"}', 'env': '{}', 'name': 'new_env',
                                  'project_id': 1}),
    ]


def test_apply_objects_and_prune_never_delete_an_extra(run):
    live = copy.deepcopy(LIVE)
    live['/views'].append({'id': 9, 'title': 'Handmade', 'position': 9})
    live['/environment'].append({'id': 6, 'name': 'handmade', 'json': '{}', 'env': '{}'})
    rc, res, fake, _ = run(None, '--apply', '--prune', '--apply-objects', live=live)
    assert [w for w in fake.writes() if w[0] == 'DELETE'] == []
    assert res['details']['objects_extra'] == ['view Handmade', 'environment handmade']


def test_keys_and_repository_are_never_written(run):
    live = _live_with('/keys', type='ssh')
    live['/repositories'][0]['git_branch'] = 'dev'
    rc, res, fake, _ = run(None, '--apply-objects', live=live)
    assert fake.writes() == [] and res['errors'] == []
    assert sorted(res['details']['objects_changed']) == ['key ansible-vault (type)', 'repository Repo (git_branch)']


def test_an_environment_holding_a_password_is_never_written(run):
    live = _live_with('/environment', password='s3cret-value', json='{"hosts_variable": "y"}')
    rc, res, fake, _ = run(None, '--apply-objects', live=live)
    assert fake.writes() == [] and rc == 1
    assert any('environment default: not written' in e for e in res['errors'])


def test_an_environment_with_registry_secrets_is_never_created(run):
    objs = copy.deepcopy(OBJECTS)
    objs['environments'].append({'name': 'needs_secret', 'json': {}, 'secrets': [{'name': 'TOKEN', 'type': 'env'}]})
    rc, res, fake, _ = run(registry(objs), '--apply-objects')
    assert fake.writes() == [] and rc == 1
    assert any('needs_secret: not written' in e for e in res['errors'])


def test_inventory_referencing_an_unknown_key_is_refused(run):
    objs = copy.deepcopy(OBJECTS)
    objs['inventories'][0]['ssh_key'] = 'nope'
    rc, res, fake, _ = run(registry(objs), '--apply-objects')
    assert fake.writes() == [] and rc == 1
    assert any("ssh_key 'nope' does not exist live" in e for e in res['errors'])


def test_a_failed_object_write_is_an_error(run):
    rc, res, fake, _ = run(None, '--apply-objects', live=_live_with('/views', position=4), write_status=500)
    assert rc == 1 and any(e.startswith('PUT view Maintain: HTTP 500') for e in res['errors'])


def test_a_view_that_cannot_be_made_is_the_first_error_shown(run):
    """The alert shows the first ERROR line; a refused new tab once ended as only "exit 1" (2026-12-31)."""
    reg = registry(copy.deepcopy(OBJECTS))
    reg['objects']['views'].append({'title': 'Machines', 'position': 7})
    reg['templates'][0]['view'] = 'Machines'
    rc, res, fake, err = run(reg, '--apply', '--apply-objects', write_status=400)
    shown = [line.strip() for line in err.splitlines() if line.strip().startswith('ERROR')]
    assert rc == 1 and shown[0].startswith('ERROR POST view Machines: HTTP 400')
    assert "unknown view 'Machines'" in shown[1]
    assert [w[1] for w in fake.writes()] == ['/views']      # no job was touched


def test_apply_objects_cannot_combine_with_descriptions_only(run):
    with pytest.raises(SystemExit):
        run(None, '--apply-objects', '--apply-descriptions-only')


# ── the real registry ────────────────────────────────────────────────────────────────────────────────────────────

def test_the_registry_renders_every_object_kind():
    reg = yaml.safe_load((ROOT / 'vars' / 'configs' / 'semaphore_templates.yaml').read_text())
    tasks = (ROOT / 'tasks' / 'common' / 'semaphore_templates_sync.yaml').read_text()
    for kind in sync.OBJECT_KINDS:
        assert reg[f'semaphore_{kind}'], kind
        assert f"'{kind}': semaphore_{kind}" in tasks, kind

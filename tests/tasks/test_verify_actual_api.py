"""tasks/docker/verify_actual_api.yaml: it asks for the budget used last, by its groupId, and an empty answer fails."""
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize('accounts,passes', [([{'name': 'Checking'}], True), ([], False)])
def test_it_asks_for_the_budget_used_last(tmp_path, accounts, passes):
    asked = []

    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append((self.path, self.headers['x-api-key']))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({'data': accounts}).encode())

        def log_message(self, *args):
            pass

    for age, name in enumerate(['current', 'deleted']):
        folder = tmp_path / 'actual_http_api/data' / name
        folder.mkdir(parents=True)
        (folder / 'metadata.json').write_text(json.dumps({'groupId': f'group-{name}', 'id': 'from-a-folder-name'}))
        os.utime(folder / 'metadata.json', (1_800_000_000 - age, 1_800_000_000 - age))

    server = HTTPServer(('127.0.0.1', 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    values = {'docker_appsdir': str(tmp_path), 'vault_docker_actual_http_api_key': 'k', '_no_log': False, 'ansible_become': False,
              'container_definitions': {'actual_http_api': {'compose': {'ports': [f'{server.server_port}:5007']}}}}
    play = [{'hosts': 'localhost', 'gather_facts': False,
             'tasks': [{'ansible.builtin.include_tasks': str(ROOT / 'tasks/docker/verify_actual_api.yaml')}]}]
    (tmp_path / 'play.yaml').write_text(json.dumps(play))
    (tmp_path / 'values.json').write_text(json.dumps(values))
    try:
        run = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local', 'play.yaml', '-e', '@values.json'],
                             cwd=tmp_path, capture_output=True, text=True, timeout=100)
    finally:
        server.shutdown()
    assert asked == [('/v1/budgets/group-current/accounts', 'k')], run.stdout
    assert (run.returncode == 0) is passes, run.stdout
    assert passes or 'the budget has no accounts' in run.stdout

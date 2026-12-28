"""Secrets hygiene (plan B9): PIA secrets never in a process's arguments, scripts/vault.sh, checked downloads."""

import http.server
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from base64 import b64encode
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
for _d in ('files/pia', 'filter_plugins'):
    if str(ROOT / _d) not in sys.path:
        sys.path.insert(0, str(ROOT / _d))

import pia_port_forward as ppf  # noqa: E402
import pia_wg_rotate  # noqa: E402

# Everything curl's config quoting and URL encoding could trip over
NASTY = 'pa"ss\\wo\\nrd +&=%#\ttab é'


# ── PIA: secrets go to curl on stdin ────────────────────────────────────────────────────────────

@pytest.fixture
def curl_calls(monkeypatch):
    calls = []
    payload = b64encode(json.dumps({'expires_at': '2027-02-01T00:00:00.123456789Z', 'port': 26676}).encode()).decode()
    answer = json.dumps({'status': 'OK', 'token': 'SECRET-token', 'payload': payload, 'signature': 'sig'})

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get('input')))
        return subprocess.CompletedProcess(cmd, 0, stdout=answer, stderr='')
    monkeypatch.setattr(ppf.subprocess, 'run', fake_run)
    return calls


@pytest.mark.parametrize('call,secrets', [
    (lambda: ppf.get_token({'pia_user': 'SECRET-user', 'pia_pass': 'SECRET-pass'}), ['SECRET-user', 'SECRET-pass']),
    (lambda: ppf.get_signature('SECRET-token', '192.0.2.1', 'server1'), ['SECRET-token']),
    (lambda: ppf.bind_port('SECRET-payload', 'SECRET-sig', '192.0.2.1', 'server1'), ['SECRET-payload', 'SECRET-sig']),
    (lambda: pia_wg_rotate.add_key('SECRET-token', '192.0.2.1', 'server1', 'pub='), ['SECRET-token']),
], ids=['get_token', 'get_signature', 'bind_port', 'add_key'])
def test_no_secret_in_the_curl_arguments(curl_calls, call, secrets):
    call()
    (argv, stdin), = curl_calls
    assert 'SECRET' not in ' '.join(argv)
    assert argv[argv.index('--config') + 1] == '-'
    for secret in secrets:
        assert secret in stdin
    if argv[0] == 'docker':
        assert argv[1:4] == ['exec', '-i', 'transmission']  # without -i curl would read an empty config


@pytest.mark.skipif(not shutil.which('curl'), reason='curl not installed')
@pytest.mark.parametrize('flags', [[], ['-G']], ids=['POST', 'GET'])
def test_curl_sends_the_same_request_from_stdin_as_from_arguments(flags):
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
            seen.append((self.command, self.path, self.headers.get('Authorization'), body))
            self.send_response(200)
            self.end_headers()
        do_POST = do_GET

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f'http://127.0.0.1:{server.server_port}/x'
        options = [('user', f'me:{NASTY}'), ('data-urlencode', f'a={NASTY}'), ('data-urlencode', 'b=2')]
        argv = [part for name, value in options for part in (f'--{name}', value)]
        base = ['curl', '-s', '--noproxy', '*', '--max-time', '10']
        subprocess.run(base + flags + argv + [url], check=True)
        subprocess.run(base + ['--config', '-'] + flags + [url], input=ppf.curl_config(options), text=True, check=True)
    finally:
        server.shutdown()
        server.server_close()
    assert len(seen) == 2 and seen[0] == seen[1]


def test_the_pia_ca_is_committed_not_downloaded():
    job = yaml.safe_load((ROOT / 'vars/configs/user_scripts/pia_port_forward.yaml').read_text())['user_script_job']
    ca = next(f['src'] for f in job['files'] if f['dest'].endswith('/ca.rsa.4096.crt'))
    assert (ROOT / ca).read_text().startswith('-----BEGIN CERTIFICATE-----')


# ── scripts/vault.sh ────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def vault(tmp_path):
    """The real script next to a throwaway vault and example."""
    (tmp_path / 'vars').mkdir()
    (tmp_path / 'scripts').mkdir()
    shutil.copy(ROOT / 'scripts' / 'vault.sh', tmp_path / 'scripts')
    secrets = tmp_path / 'vars' / 'secrets.yaml'
    secrets.write_text('vault_x: s3cret\n')
    (tmp_path / 'vars' / 'secrets.yaml.example').write_text('vault_x: ""\n# vault_maybe: ""\n')
    (tmp_path / 'pass').write_text('test\n')

    def run(*action, password=True):
        env = {k: v for k, v in os.environ.items() if k != 'ANSIBLE_VAULT_PASSWORD_FILE'}
        if password:
            env['ANSIBLE_VAULT_PASSWORD_FILE'] = str(tmp_path / 'pass')
        out = subprocess.run([str(tmp_path / 'scripts' / 'vault.sh'), *action], capture_output=True, text=True, env=env,
                             check=False)
        return out.returncode, out.stdout + out.stderr

    return run, secrets


def test_vault_encrypt_and_decrypt(vault):
    run, secrets = vault
    rc, out = run()
    assert rc == 0 and 'DECRYPTED' in out
    rc, out = run('encrypt', password=False)
    assert rc != 0 and 'ANSIBLE_VAULT_PASSWORD_FILE' in out
    assert secrets.read_text() == 'vault_x: s3cret\n'

    rc, out = run('encrypt')
    assert rc == 0, out
    encrypted = secrets.read_text()
    assert encrypted.startswith('$ANSIBLE_VAULT')
    rc, out = run('encrypt')
    assert rc != 0 and 'already encrypted' in out and secrets.read_text() == encrypted
    rc, out = run('status', password=False)
    assert rc == 0 and 'is encrypted' in out

    rc, out = run('decrypt')
    assert rc == 0, out
    assert secrets.read_text() == 'vault_x: s3cret\n'
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o600


@pytest.mark.parametrize('content,ok,says', [
    ('vault_x: s3cret\n', True, '1 keys in the vault, 1 required'),
    ('vault_x: s3cret\nvault_maybe: s3cret\n', True, '2 keys in the vault'),
    ('vault_other2: s3cret\n', False, 'Missing: vault_x:\nNot in the example: vault_other2:'),
])
def test_vault_validate_names_keys_never_values(vault, content, ok, says):
    run, secrets = vault
    secrets.write_text(content)
    assert run('encrypt')[0] == 0
    encrypted = secrets.read_text()
    rc, out = run('validate')
    assert (rc == 0) is ok and says in out and 's3cret' not in out, out
    assert secrets.read_text() == encrypted


def test_vault_has_no_other_action(vault):
    run, _ = vault
    rc, out = run('change')
    assert rc != 0 and "unknown action 'change'" in out


# ── Beszel agent ────────────────────────────────────────────────────────────────────────────────

def test_the_first_beszel_install_is_a_fixed_checked_release():
    pin = yaml.safe_load((ROOT / 'vars/configs/beszel.yaml').read_text())['beszel_agent_first_install']
    assert set(pin['sha256']) == {'amd64', 'arm64'}
    assert all(len(digest) == 64 for digest in pin['sha256'].values())
    tasks = yaml.safe_load((ROOT / 'roles/beszel_agent/tasks/main.yaml').read_text())
    install = next(t for t in tasks if 'block' in t)
    assert install['when'] == 'not _beszel_agent_binary.stat.exists'  # an installed agent is left to its update timer
    download = install['block'][0]['ansible.builtin.get_url']
    assert '/latest/' not in download['url'] and download['checksum'].startswith('sha256:')

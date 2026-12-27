"""The apt signing key task of tasks/host/bootstrap_host.yaml: a failed download leaves no key file behind.

The task has `creates: <key file>`, so an empty file after a failed download would make every later run skip it. Runs the
real task with ansible-playbook, with stand-ins for curl and gpg.
"""
import pytest
import yaml

from test_backup_restore_tasks import ROOT, Env

TASK = 'Add apt repository signing keys'


def _run(tmp_path, curl, gpg='cat "$5" > "$4"'):
    env = Env(tmp_path)
    for name, body in (('curl', curl), ('gpg', gpg)):
        (env.bin / name).write_text('#!/bin/sh\n%s\n' % body)
        (env.bin / name).chmod(0o755)
    tasks = yaml.safe_load((ROOT / 'tasks' / 'host' / 'bootstrap_host.yaml').read_text())
    keys = tmp_path / 'keyrings'
    keys.mkdir(exist_ok=True)
    rc, out = env.run([t for t in tasks if t['name'] == TASK], play_vars={
        'apt_keyrings_dir': str(keys),
        '_host': {'apt_repos': [{'key_name': 'x.gpg', 'key_url': 'https://example.com/key', 'entry': 'deb x'}]}})
    return rc, out, keys / 'x.gpg'


@pytest.mark.parametrize('curl,gpg', [
    ('exit 22', 'cat "$5" > "$4"'),
    ('echo half > "$3"; exit 18', 'cat "$5" > "$4"'),
    ('echo "<html>" > "$3"', 'touch "$4"; exit 2'),
], ids=['no answer', 'cut off', 'not a key'])
def test_a_failed_download_fails_and_leaves_no_file(tmp_path, curl, gpg):
    rc, out, key = _run(tmp_path, curl, gpg)
    assert rc != 0, out
    assert not key.exists()


def test_a_good_download_installs_the_key(tmp_path):
    rc, out, key = _run(tmp_path, 'echo KEY > "$3"')
    assert rc == 0, out
    assert key.read_text() == 'KEY\n' and key.stat().st_mode & 0o777 == 0o644

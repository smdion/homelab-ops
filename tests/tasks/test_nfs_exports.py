"""roles/nfs owns /etc/exports.d/homelab.exports: the real tasks against scratch files, with a stub exportfs."""
import yaml

from test_backup_restore_tasks import Env, ROOT

NAMES = ['Look for the exports file', 'Create the exports folder', 'Write the NFS exports', 'Reload NFS exports']
A = {'path': '/opt', 'clients': '192.0.2.0/24(rw,no_subtree_check)'}
B = {'path': '/srv/b', 'clients': '192.0.2.7(ro)'}


def test_the_file_follows_the_list(tmp_path):
    env = Env(tmp_path)
    calls = tmp_path / 'exportfs.log'
    stub = env.bin / 'exportfs'
    stub.write_text('#!/bin/sh\necho "$*" >> "%s"\n' % calls)
    stub.chmod(0o755)
    etc = tmp_path / 'etc'
    etc.mkdir()
    own = etc / 'exports.d' / 'homelab.exports'
    text = (ROOT / 'roles/nfs/tasks/main.yaml').read_text().replace('/etc/exports', str(etc / 'exports'))
    tasks = [t for t in yaml.safe_load(text) if t['name'] in NAMES]
    assert len(tasks) == len(NAMES)

    def run(*exports):
        rc, out = env.run(tasks, play_vars={'nfs_exports': list(exports)})
        assert rc == 0, out
        reloads = len(calls.read_text().splitlines()) if calls.exists() else 0
        lines = [line for line in own.read_text().splitlines() if not line.startswith('#')] if own.exists() else None
        return lines, reloads

    line_a, line_b = ('%(path)s %(clients)s' % e for e in (A, B))
    assert run() == (None, 0)                         # a host without exports: nothing is made
    assert run(A) == ([line_a], 1)
    assert run(A) == ([line_a], 1)                    # nothing changed, no reload
    assert run(A, B) == ([line_a, line_b], 2)
    assert run(B) == ([line_b], 3)                    # A is gone
    assert run() == ([], 4)

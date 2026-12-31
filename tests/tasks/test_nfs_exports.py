"""roles/nfs owns /etc/exports.d/homelab.exports: the real tasks against scratch files, with a stub exportfs."""
import yaml

from test_backup_restore_tasks import Env, ROOT

NAMES = ['Look for the exports file', 'Create the exports folder', 'Write the NFS exports',
         'Take the same exports out of /etc/exports', 'Reload NFS exports']
A = {'path': '/opt', 'clients': '192.0.2.0/24(rw,no_subtree_check)'}
B = {'path': '/srv/b', 'clients': '192.0.2.7(ro)'}


def test_the_file_follows_the_list_and_old_lines_move_out_of_etc_exports(tmp_path):
    env = Env(tmp_path)
    calls = tmp_path / 'exportfs.log'
    stub = env.bin / 'exportfs'
    stub.write_text('#!/bin/sh\necho "$*" >> "%s"\n' % calls)
    stub.chmod(0o755)
    etc = tmp_path / 'etc'
    etc.mkdir()
    old, own = etc / 'exports', etc / 'exports.d' / 'homelab.exports'
    old.write_text('# a comment\n/opt 192.0.2.0/24(rw,no_subtree_check)\n/optional 192.0.2.9(ro)\n')
    text = (ROOT / 'roles/nfs/tasks/main.yaml').read_text().replace('/etc/exports', str(old))
    tasks = [t for t in yaml.safe_load(text) if t['name'].replace(str(old), '/etc/exports') in NAMES]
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
    assert old.read_text() == '# a comment\n/optional 192.0.2.9(ro)\n'      # only the same path left the old file
    assert run(A) == ([line_a], 1)                    # nothing changed, no reload
    assert run(A, B) == ([line_a, line_b], 2)
    assert run(B) == ([line_b], 3)                    # A is gone
    assert run() == ([], 4)

"""scripts/ci.sh: the checks CI and `make check` share, and the scratch copy that keeps the vault file out of it."""
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/ci.sh'


def steps():
    return re.search(r'^STEPS=\((.*)\)$', SCRIPT.read_text(), re.M).group(1).split()


def test_ci_and_make_run_every_step():
    workflow = (ROOT / '.github/workflows/checks.yml').read_text()
    assert re.findall(r'run: scripts/ci\.sh (\w+)$', workflow, re.M) == steps()
    assert re.search(r'^STEPS := (.*)$', (ROOT / 'Makefile').read_text(), re.M).group(1).split() == steps()


@pytest.fixture
def repo(tmp_path):
    """A small repo with an encrypted-looking vault file, an uncommitted check and a deleted file."""
    root = tmp_path / 'repo'
    (root / 'scripts').mkdir(parents=True)
    (root / 'vars').mkdir()
    (root / 'scripts/ci.sh').write_text(SCRIPT.read_text())
    (root / 'scripts/check_gone.py').write_text('raise SystemExit("still here")\n')
    (root / 'vars/secrets.yaml').write_text('encrypted\n')
    (root / 'vars/secrets.yaml.example').write_text('example\n')
    git = ['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@example.com']
    for args in (['init', '-q'], ['add', '-A'], ['commit', '-qm', 'x']):
        subprocess.run([*git, *args], check=True)
    (root / 'scripts/check_gone.py').unlink()
    (root / 'scripts/check_new.py').write_text(
        'import subprocess\n'
        'print("vault:", open("vars/secrets.yaml").read().strip())\n'
        'print("head:", subprocess.check_output(["git", "show", "HEAD:vars/secrets.yaml"], text=True).strip())\n')
    return root


def run(repo, *args):
    env = {**os.environ, 'TMPDIR': str(repo.parent), 'KEEP': '1'}
    return subprocess.run(['bash', 'scripts/ci.sh', *args], cwd=repo, env=env, capture_output=True, text=True)


def test_local_checks_the_working_tree_in_a_copy(repo):
    done = run(repo, 'local', 'repo')
    assert done.returncode == 0, done.stdout + done.stderr
    log = next(repo.parent.glob('ci-check.*/repo.log')).read_text()
    assert 'vault: example' in log and 'head: encrypted' in log   # the example to read, the committed file to check
    assert 'check_gone' not in log
    assert (repo / 'vars/secrets.yaml').read_text() == 'encrypted\n'
    assert not list(repo.parent.glob('ci-check.*/tree'))


def test_a_failing_step_fails_the_run_and_shows_its_output(repo):
    (repo / 'scripts/check_bad.py').write_text('raise SystemExit("this is wrong")\n')
    done = run(repo, 'local', 'repo')
    assert done.returncode == 1
    assert 'FAIL  repo' in done.stdout and 'this is wrong' in done.stdout


def test_an_unknown_step_is_refused(repo):
    assert run(repo, 'local', 'nope').returncode == 2
    assert run(repo).returncode == 2

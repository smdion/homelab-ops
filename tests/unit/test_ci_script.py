"""scripts/ci.sh: the checks CI and `make check` share, and the scratch copy that keeps the vault file out of it."""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts/ci.sh'
WORKFLOW = ROOT / '.github/workflows/checks.yml'


def steps():
    return re.search(r'^STEPS=\((.*)\)$', SCRIPT.read_text(), re.M).group(1).split()


def test_ci_and_make_run_every_step():
    workflow = WORKFLOW.read_text()
    assert sorted(re.findall(r'run: scripts/ci\.sh (\w+)$', workflow, re.M)) == sorted(steps())
    assert re.search(r'^STEPS := (.*)$', (ROOT / 'Makefile').read_text(), re.M).group(1).split() == steps()


def test_the_required_check_waits_for_every_job():
    jobs = yaml.safe_load(WORKFLOW.read_text())['jobs']
    final = jobs.pop('checks')
    assert sorted(final['needs']) == sorted(jobs)
    assert final['if'] == 'always()'   # a skipped required check would count as passed
    assert f'''[ "$RESULTS" = "{' '.join(['success'] * len(jobs))}" ]''' in final['steps'][0]['run']


def test_ci_runs_every_part_of_the_tests():
    parts = yaml.safe_load(WORKFLOW.read_text())['jobs']['tests']['strategy']['matrix']['part']
    assert parts == [f'{n}/{len(parts)}' for n in range(1, len(parts) + 1)]


def collect(folder, part, *args):
    env = {**os.environ, 'PYTHONPATH': str(ROOT / 'tests'), 'TESTS_PART': part}
    return subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '-p', 'ci_parts', *args,
                           str(folder)], cwd=folder, env=env, capture_output=True, text=True)


def test_the_parts_together_are_every_test_once(tmp_path):
    (tmp_path / 'test_a.py').write_text(
        'import pytest\n@pytest.mark.parametrize("n", range(5))\ndef test_a(n): pass\ndef test_b(): pass\n')
    (tmp_path / 'test_c.py').write_text('def test_c(): pass\n')

    def names(part):
        return re.findall(r'^test_\S+::\S+$', collect(tmp_path, part, '--collect-only').stdout, re.M)

    everything = names('')
    assert len(everything) == 7
    split = [names(f'{n}/3') for n in (1, 2, 3)]
    assert [len(part) for part in split] == [3, 2, 2]
    assert sorted(sum(split, [])) == sorted(everything)
    assert '2 passed' in collect(tmp_path, '3/3', '-n', '2').stdout   # and with several workers


@pytest.mark.parametrize('part', ['4/3', '0/3', '2', 'x'])
def test_a_wrong_part_stops_the_run(tmp_path, part):
    (tmp_path / 'test_a.py').write_text('def test_a(): pass\n')
    done = collect(tmp_path, part)
    assert done.returncode != 0 and 'TESTS_PART must be' in done.stdout + done.stderr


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

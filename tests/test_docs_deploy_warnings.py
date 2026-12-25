"""deploy_docs.yaml "Check for MkDocs build warnings": only MkDocs' own WARNING log lines count.

Material for MkDocs prints a "MkDocs 2.0 is incompatible" banner with the word WARNING in it on every build. Counted
as a build warning it made every deploy a "partial" with a Discord post (task 31751, the first run after #246 turned
that notification on). The build also runs with NO_MKDOCS_2_WARNING=1, which hides the banner.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _task(name):
    def walk(tasks):
        for t in tasks:
            if t.get('name') == name:
                return t
            found = walk(t.get('block', []) + t.get('rescue', []) + t.get('always', []))
            if found:
                return found
        return None
    for play in yaml.safe_load((ROOT / 'deploy_docs.yaml').read_text()):
        found = walk(play.get('tasks', []))
        if found:
            return found
    raise AssertionError(name)


PATTERN = re.search(r"select\('search', '([^']+)'\)",
                    _task('Check for MkDocs build warnings')['ansible.builtin.set_fact']['_mkdocs_warnings']).group(1)
BANNER = '\x1b[31m │  ⚠  WARNING – MkDocs 2.0 is incompatible with Material for MkDocs\x1b[0m'


def _warnings(lines):
    return [line for line in lines if re.search(PATTERN.replace('\\\\', '\\'), line)]


def test_the_material_banner_is_not_a_build_warning():
    assert _warnings([BANNER, 'INFO    -  Documentation built in 24.56 seconds']) == []


def test_a_mkdocs_warning_still_counts():
    line = "WARNING -  Doc file 'index.md' contains a link 'gone.md', but the target is not found among documentation files."
    assert _warnings([BANNER, line]) == [line]


def test_the_build_hides_the_banner():
    assert _task('Build MkDocs site')['environment'] == {'NO_MKDOCS_2_WARNING': '1'}

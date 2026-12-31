"""tasks/health/: a check file is named after what it checks, and its first line gives the CHECK number that docs, comments
and job output use. The play that includes it shows the same number."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FILES = sorted((ROOT / 'tasks' / 'health').glob('*.yaml'))
HEADER = re.compile(r'^---\n# CHECK (\d+b?) — ')
INCLUDE = re.compile(r'- name: CHECK (\d+b?) — .*\n\s+ansible\.builtin\.include_tasks: tasks/health/(\w+)\.yaml')
NOT_CHECKS = re.compile(r'^(setup|report)_|^(alert_on_change|sync_estate_apps)$')


def _numbers():
    return {f.stem: m.group(1) for f in FILES if (m := HEADER.match(f.read_text()))}


def test_a_check_file_has_its_number_in_the_header_and_not_in_its_name():
    assert [f.name for f in FILES if f.name[0].isdigit()] == []
    assert [f.stem for f in FILES if not NOT_CHECKS.search(f.stem) and f.stem not in _numbers()] == []


def test_no_two_checks_share_a_number():
    numbers = list(_numbers().values())
    assert len(numbers) > 40 and len(set(numbers)) == len(numbers)


def test_the_plays_include_every_check_under_its_own_number():
    included = {name: number for play in ('maintain_health.yaml', 'maintain_weekly_check.yaml')
                for number, name in INCLUDE.findall((ROOT / play).read_text())}
    assert included == _numbers()

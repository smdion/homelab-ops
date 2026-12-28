""".ansible-lint-ignore only gets shorter: it holds what broke two rules on the day they were turned on (roadmap C16).

A file that is fixed leaves the list, and MOST goes down with it. New code follows the rules or says why not, with a
`# noqa: <rule> <reason>` on the task.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = {'no-changed-when', 'risky-shell-pipe'}
MOST = {'no-changed-when': 30, 'risky-shell-pipe': 53}    # started at 30 and 54; only ever lower these


def entries():
    lines = (ROOT / '.ansible-lint-ignore').read_text().splitlines()
    return [tuple(line.split()) for line in lines if line.strip() and not line.startswith('#')]


def test_only_the_two_rules_and_files_that_exist():
    assert [e for e in entries() if len(e) != 2 or e[1] not in RULES or not (ROOT / e[0]).is_file()] == []
    assert len(set(entries())) == len(entries())


def test_the_list_only_gets_shorter():
    count = {rule: sum(1 for e in entries() if e[1] == rule) for rule in RULES}
    assert count == MOST, 'fixed a file: lower MOST. Added one: fix the task instead'

#!/usr/bin/env python3
"""A playbook holds the hosts, the order, the alert and the log. With more than MOST steps of its own, they move to a role
or a task file, or its header says in one line why they stay:

    # More than ten steps, kept here: <reason>

Not counted, because they do nothing to a machine or only call something else: includes and imports, set_fact, assert,
debug and fail. The line goes again when the playbook no longer needs it.
"""
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
MOST = 10
REASON = re.compile(r"^# More than ten steps, kept here: \S", re.M)
NOT_COUNTED = re.compile(r"^(ansible\.builtin\.)?(include_\w+|import_\w+|set_fact|assert|debug|fail)$")


class Loader(yaml.SafeLoader):
    """Reads !vault and !unsafe values as nothing: only the task keys matter here."""


Loader.add_multi_constructor("!", lambda loader, suffix, node: None)


def own_steps(tasks) -> int:
    """The steps in a task list, those inside its blocks included."""
    count = 0
    for task in tasks or []:
        if "block" in task:
            count += sum(own_steps(task.get(part)) for part in ("block", "rescue", "always"))
        elif not any(NOT_COUNTED.match(key) for key in task):
            count += 1
    return count


def problem(name: str, text: str):
    """What is wrong with one playbook, or None."""
    plays = [p for p in yaml.load(text, Loader) or [] if isinstance(p, dict)]
    steps = sum(own_steps(play.get(part)) for play in plays for part in ("pre_tasks", "tasks", "post_tasks", "handlers"))
    reason = REASON.search(text)
    if steps > MOST and not reason:
        return (f"{name}: {steps} steps of its own (more than {MOST}). Move them to a role or a task file, or add the header "
                "line '# More than ten steps, kept here: <reason>'")
    if steps <= MOST and reason:
        return f"{name}: only {steps} steps of its own, so the line '# More than ten steps, kept here' can go"
    return None


def main() -> int:
    playbooks = [p for p in sorted(ROOT.glob("*.yaml")) if re.search(r"^# Category:", p.read_text(), re.M)]
    problems = [found for p in playbooks if (found := problem(p.name, p.read_text()))]
    for line in problems:
        print(f"ERROR: {line}")
    if not problems:
        print(f"playbook steps OK ({len(playbooks)} playbooks)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

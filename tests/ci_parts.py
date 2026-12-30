"""Pytest plugin: run one part of the tests. TESTS_PART=2/3 keeps every third test, starting with the second.

CI runs the parts side by side (.github/workflows/checks.yml). Counting single tests instead of files spreads the slow
playbook tests, which sit together in a few files. Without TESTS_PART everything runs. scripts/ci.sh loads it with
-p; it is no conftest.py, because the filter plugin tests import their own by that name.
"""
import os
import re

import pytest


def wanted():
    """(part, parts), or None when everything runs."""
    value = os.environ.get('TESTS_PART')
    if not value:
        return None
    match = re.fullmatch(r'([1-9]\d*)/([1-9]\d*)', value)
    if not match or int(match[1]) > int(match[2]):
        raise pytest.UsageError(f'TESTS_PART must be <part>/<parts>, such as 2/3, not {value!r}')
    return int(match[1]), int(match[2])


def pytest_configure(config):
    wanted()   # a wrong value stops the run before anything is collected


def pytest_collection_modifyitems(config, items):
    if not wanted():
        return
    part, parts = wanted()
    config.hook.pytest_deselected(items=[test for n, test in enumerate(items) if n % parts != part - 1])
    items[:] = items[part - 1::parts]

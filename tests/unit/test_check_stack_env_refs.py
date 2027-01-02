"""scripts/check_stack_env_refs.py: a compose ${VAR} its stack .env never defines fails CI.

scripts/stack_env.py states which variables roles/docker_stacks/templates/env.j2 writes; these tests pin that to the
template itself, and the parsing rules (escaped $$, defaults) that keep the check from flagging what compose handles on
its own.
"""

import importlib.util
import re
from pathlib import Path

import jinja2
import pytest

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = (ROOT / 'roles' / 'docker_stacks' / 'templates' / 'env.j2').read_text()
_spec = importlib.util.spec_from_file_location('check_stack_env_refs', ROOT / 'scripts' / 'check_stack_env_refs.py')
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


def _written(stack_def, members):
    """The keys the real template writes."""
    shared = {name: 'x' for name in re.findall(r"'value': (docker_\w+)", TEMPLATE)}
    text = jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined).from_string(TEMPLATE).render(
        _current_stack='s', inventory_hostname='h', stack_definitions={'s': stack_def},
        container_definitions={name: {'stack': 's', **c} for name, c in members.items()}, **shared)
    return set(re.findall(r'^(\w+)=', text, re.M))


@pytest.mark.parametrize('stack_def', [{}, {'globals': []}, {'globals': ['tz', 'appsdir'], 'env_extra': 'ONE=1\n# no\nTWO=2'}])
def test_the_rules_match_the_template(stack_def):
    members = {'my-app': {'image': 'i', 'tag': 't', 'env': {'APP_KEY': 'x'}, 'compose': {}},
               'other_app': {'image': 'i', 'tag': 't', 'compose': {'image_var': 'OTH'}}}
    assert check.defined_vars(stack_def, members) == _written(stack_def, members)


def test_unfed_flags_only_plain_undefined_refs():
    text = 'A: "${DEFINED}" B: "${MISSING}" C: "$${SHELL_ONLY}" D: "${OPT:-x}" E: "${REQ:?set it}" F: "${ALT:+y}"'
    assert check.unfed(text, {'DEFINED'}) == ['MISSING']


def test_repo_has_no_unfed_refs(capsys):
    assert check.main() == 0, capsys.readouterr().out

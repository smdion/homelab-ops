"""scripts/check_stack_env_refs.py: a compose ${VAR} its stack .env never defines fails CI.

The script re-states which variables roles/docker_stacks/templates/env.j2 writes; these tests pin that to the template itself, and the
parsing rules (escaped $$, defaults) that keep it from flagging what compose handles on its own.
"""

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('check_stack_env_refs', ROOT / 'scripts' / 'check_stack_env_refs.py')
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


def test_globals_match_env_template():
    text = (ROOT / 'roles' / 'docker_stacks' / 'templates' / 'env.j2').read_text()
    pairs = dict(re.findall(r"'(\w+)':\s*\{'env_var':\s*'(\w+)'", text))
    assert pairs == check.GLOBALS
    default = re.search(r"_default_globals = \[([^\]]*)\]", text).group(1)
    assert re.findall(r"'(\w+)'", default) == check.DEFAULT_GLOBALS


def test_unfed_flags_only_plain_undefined_refs():
    text = 'A: "${DEFINED}" B: "${MISSING}" C: "$${SHELL_ONLY}" D: "${OPT:-x}" E: "${REQ:?set it}" F: "${ALT:+y}"'
    assert check.unfed(text, {'DEFINED'}) == ['MISSING']


def test_defined_vars_sources():
    stack_def = {'globals': ['tz', 'appsdir'], 'env_extra': 'EXTRA_ONE=1\n# comment\nEXTRA_TWO=2'}
    members = {
        'my-app': {'env': {'APP_KEY': 'x'}, 'compose': {}},
        'other': {'compose': {'image_var': 'OTH'}},
    }
    defined = check.defined_vars('s', stack_def, members)
    assert {'TZ', 'APPSDIR', 'MY_APP_IMAGE', 'MY_APP_TAG', 'OTH_IMAGE', 'OTH_TAG', 'APP_KEY',
            'EXTRA_ONE', 'EXTRA_TWO'} <= defined
    assert 'PUID' not in defined   # not in this stack's globals


def test_repo_has_no_unfed_refs(capsys):
    assert check.main() == 0, capsys.readouterr().out

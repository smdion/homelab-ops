"""roles/docker_stacks/templates/env.j2 quotes every .env value (plan B6 / LR-S16).

The q() macro is taken from the template itself and rendered against values holding $, quotes, #, spaces and
backslashes. Where a docker compose binary is available (the CI runner has one; COMPOSE_BIN overrides) the
rendered lines are fed to `docker compose config` and the value each variable ends up with must equal the input:
the quoting must not change what the container sees. A value holding ${ is the one deliberate exception, it keeps
compose interpolation.
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / 'roles' / 'docker_stacks' / 'templates' / 'env.j2').read_text()
MACRO = re.search(r"\{%- macro q\(value\) -%\}.*?\{%- endmacro -%\}", TEMPLATE, re.S).group(0)
_ENV = jinja2.Environment()

LITERALS = {
    'PLAIN': 'plain',
    'DOLLAR': 'a$b',
    'DOLLAR_END': 'pa$$word$',
    'HASH': 'a #not-a-comment',
    'HASH_TIGHT': 'a#b',
    'SPACES': '  lead and trail  ',
    'SINGLE': "it's",
    'DOUBLE': 'say "hi"',
    'BOTH': '''it's "both" $x''',
    'BACKSLASH': 'back\\slash \\n',
    'QUOTES_ONLY': "'A;A'",
    'JMES': "contains(groups, 'Admin') && 'Admin' || 'Viewer'",
    'CRON': '0 0 4 * * *',
    'EQUALS': 'k=v&x=y',
    'EMPTY': '',
}


def q(value):
    return _ENV.from_string(MACRO + '{{ q(v) }}').render(v=value)


def test_macro_is_used_for_every_value_line():
    # Globals, image/tag and env values all go through q(); env_extra stays raw Jinja.
    assert '={{ q(_global_map[g].value) }}' in TEMPLATE
    assert '_IMAGE={{ q(def.image) }}' in TEMPLATE
    assert '_TAG={{ q(def.tag) }}' in TEMPLATE
    assert '{{ k }}={{ q(v) }}' in TEMPLATE
    assert re.search(r"^\{\{ \w+ \}\}=\{\{ (?!q\()", TEMPLATE, re.M) is None


@pytest.mark.parametrize('value,expected', [
    ('plain', "'plain'"),
    ('a$b', "'a$b'"),
    ('a #c', "'a #c'"),
    ("it's", '"it\'s"'),
    ('''it's "x" $y \\z''', '"it\'s \\"x\\" $$y \\\\z"'),
    ('${OTHER}/sub', '"${OTHER}/sub"'),
    (3, "'3'"),
])
def test_quoting_rules(value, expected):
    assert q(value) == expected


def _compose():
    if os.environ.get('COMPOSE_BIN'):
        return os.environ['COMPOSE_BIN'].split()
    for cmd in (['docker', 'compose'], ['docker-compose']):
        if shutil.which(cmd[0]) and subprocess.run(cmd + ['version'], capture_output=True, check=False).returncode == 0:
            return cmd
    return None


COMPOSE = _compose()


def _effective(tmp_path, lines, keys):
    (tmp_path / '.env').write_text('\n'.join(lines) + '\n')
    env = '\n'.join(f'      {k}: ${{{k}}}' for k in keys)
    (tmp_path / 'docker-compose.yaml').write_text(f'services:\n  x:\n    image: alpine\n    environment:\n{env}\n')
    out = subprocess.run(COMPOSE + ['config', '--format', 'json'], cwd=tmp_path, capture_output=True, text=True,
                         check=True, env=dict(os.environ, COMPOSE_PROJECT_NAME='envquote'))
    # compose prints a literal $ as $$ in its config output
    return {k: v.replace('$$', '$') for k, v in json.loads(out.stdout)['services']['x']['environment'].items()}


@pytest.mark.skipif(COMPOSE is None, reason='no docker compose binary (set COMPOSE_BIN)')
def test_compose_reads_back_every_literal_unchanged(tmp_path):
    lines = [f'{k}={q(v)}' for k, v in LITERALS.items()]
    assert _effective(tmp_path, lines, list(LITERALS)) == LITERALS


@pytest.mark.skipif(COMPOSE is None, reason='no docker compose binary (set COMPOSE_BIN)')
def test_compose_keeps_interpolation_for_dollar_brace(tmp_path):
    # Not a literal on purpose: a value holding ${ is meant for compose. It sees the process environment
    # (in-file references are not resolved), so the test supplies BASE that way.
    lines = ['REF=' + q('${BASE}/sub')]
    os.environ['BASE'] = '/base'
    try:
        assert _effective(tmp_path, lines, ['REF']) == {'REF': '/base/sub'}
    finally:
        del os.environ['BASE']


@pytest.mark.skipif(COMPOSE is None, reason='no docker compose binary (set COMPOSE_BIN)')
def test_unquoted_lines_were_changed_by_compose(tmp_path):
    # Why the quoting exists: the old unquoted form lost data on these.
    lines = [f'{k}={LITERALS[k]}' for k in ('DOLLAR', 'HASH', 'QUOTES_ONLY')]
    got = _effective(tmp_path, lines, ['DOLLAR', 'HASH', 'QUOTES_ONLY'])
    assert got == {'DOLLAR': 'a', 'HASH': 'a', 'QUOTES_ONLY': 'A;A'}

"""tasks/monitoring/dozzle_sync.yaml removal floor (plan B6, remediation #11).

The agent-list fix replaces the hub's list with the desired one, so a bad render (an empty or tiny desired list)
would remove every agent. Like files/beszel/beszel_sync.py MIN_DESIRED, a change that removes agents is refused while
fewer than dozzle_min_desired_agents (default 3) are desired. The task's own `when:` is rendered here.
"""
import sys
from pathlib import Path

import jinja2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'filter_plugins'))

import health  # noqa: E402

TASKS = yaml.safe_load((ROOT / 'tasks' / 'monitoring' / 'dozzle_sync.yaml').read_text())
_ENV = jinja2.Environment()
_ENV.filters['bool'] = lambda v: v if isinstance(v, bool) else str(v).lower() in ('1', 'true', 'yes', 'on')


def _task(name):
    return next(t for t in TASKS if t.get('name', '').startswith(name))


def _when(task, **ctx):
    return all(_ENV.from_string('{{ (%s) | string }}' % cond).render(**ctx) == 'True' for cond in task['when'])


REFUSE = _task('Refuse removals while the desired agent list is below the floor')


@pytest.mark.parametrize('desired,extra,floor,refused', [
    ([], ['a', 'b'], None, True),          # empty render would wipe the hub
    (['a', 'b'], ['c'], None, True),       # below the default floor of 3
    (['a', 'b', 'c'], ['d'], None, False),  # at the floor: removals allowed
    (['a'], [], None, False),              # nothing to remove: additions go ahead
    (['a', 'b'], ['c'], 2, False),         # floor overridden
])
def test_floor(desired, extra, floor, refused):
    ctx = {'_dz_desired': desired, '_dozzle_result': {'extra': extra}}
    if floor is not None:
        ctx['dozzle_min_desired_agents'] = floor
    assert _when(REFUSE, **ctx) is refused


def test_fix_block_skips_when_refused():
    fix = _task("Fix the hub's agent list")
    assert 'not _dozzle_result.refused | bool' in fix['when']
    compare = _task('Compare desired and live')
    assert "refused: false" in yaml.safe_dump(compare)


def test_health_check_reports_refusal():
    result = dict.fromkeys(('missing', 'extra', 'unreachable', 'names_drift', 'names_unreadable'), [])
    result.update(rules_drift=False, rules_unmounted=False, refused=True, refuse_reason='only 1 desired')
    assert health.dozzle_findings(result) == ['Agent list fix would be refused: only 1 desired']

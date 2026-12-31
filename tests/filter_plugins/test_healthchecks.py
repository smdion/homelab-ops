"""filter_plugins/healthchecks.py and vars/configs/records/healthchecks.yaml (plan O9)."""

import sys
from pathlib import Path

import pytest
import yaml
from ansible.errors import AnsibleFilterError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
from healthchecks import healthchecks_drift, unique_key  # noqa: E402

CONFIG = yaml.safe_load((ROOT / 'vars' / 'configs' / 'records' / 'healthchecks.yaml').read_text())
URL = 'https://hc-ping.com/01234567-89ab-cdef-0123-456789abcdef'
WANT = [{'label': 'Run', 'ping_url': URL, 'want': {'schedule': '0 7,19 * * *', 'tz': 'America/Chicago', 'grace': 3600}}]


def live(**changes):
    return [{'unique_key': unique_key(URL), 'status': 'up', 'schedule': '0 7,19 * * *', 'tz': 'America/Chicago',
             'grace': 3600, **changes}]


def test_unique_key_uses_the_first_half_of_the_uuid():
    assert unique_key(URL) == 'fe5567e8d769550852182cdf69d74bb16dff8e29'
    assert unique_key(URL.upper()) == unique_key(URL + '/fail') == unique_key(URL)
    assert unique_key('') is None


def test_equal_checks_have_no_drift_and_down_is_not_drift():
    assert healthchecks_drift(live(), WANT) == []
    assert healthchecks_drift(live(status='down'), WANT) == []


def test_utc_schedule_is_reported():
    assert healthchecks_drift(live(tz='UTC'), WANT) == ['Run: tz is UTC, want America/Chicago']


def test_paused_missing_and_unset_are_reported_without_the_ping_url():
    out = (healthchecks_drift(live(status='paused'), WANT) + healthchecks_drift([], WANT)
           + healthchecks_drift(live(), [{**WANT[0], 'ping_url': ''}]))
    assert len(out) == 3 and 'paused' in out[0]
    assert not any('01234567' in line for line in out)


def test_an_answer_without_checks_fails():
    with pytest.raises(AnsibleFilterError):
        healthchecks_drift(None, WANT)


def test_schedule_matches_the_health_template():
    def fields(cron):
        minute, rest = cron.split(' ', 1)
        hours, rest = rest.split(' ', 1)
        return int(minute), [int(h) for h in hours.split(',')], rest

    registry = yaml.safe_load((ROOT / 'vars' / 'configs' / 'semaphore_templates.yaml').read_text())
    crons = [s['cron'] for t in registry['semaphore_templates'] if t.get('playbook') == 'maintain_health.yaml'
             for s in t.get('schedule') or []]
    want = [c['want']['schedule'] for c in CONFIG['healthchecks_checks'] if 'schedule' in c['want']]
    assert [fields(c) for c in crons] == [fields(c) for c in want]

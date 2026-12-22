"""scripts/check_semaphore_templates.py schedule_problems: registry pauses must be explicit and explained."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('check_semaphore_templates', ROOT / 'scripts' / 'check_semaphore_templates.py')
chk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chk)


def _t(*sched):
    return [{'name': 'Maintain — Example', 'schedule': list(sched)}]


def test_plain_and_paused_schedules_pass():
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'name': 'Sun'})) == []
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'active': False, 'paused_reason': 'owner pause'})) == []


def test_pause_without_reason_fails():
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'active': False})) == [
        'Maintain — Example @ 0 1 * * 0: a paused schedule (active: false) needs a paused_reason']
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'active': False, 'paused_reason': '  '}))


def test_active_true_reason_without_pause_and_unknown_keys_fail():
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'active': True}))
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'paused_reason': 'x'}))
    assert chk.schedule_problems(_t({'cron': '0 1 * * 0', 'enabled': False}))
    assert chk.schedule_problems(_t({'name': 'no cron'}))


def test_the_registry_passes():
    import yaml
    reg = yaml.safe_load((ROOT / 'vars' / 'configs' / 'semaphore_templates.yaml').read_text())
    assert chk.schedule_problems(reg['semaphore_templates']) == []

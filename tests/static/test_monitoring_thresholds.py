"""The one threshold set (plan O3, owner decision D19): group_vars/all/38_monitoring_thresholds.yaml.

maintain_health's disk / memory thresholds and Beszel's CPU / Memory / Disk alerts must come from it, so the two can
not drift apart again: health's disk "critical" is Beszel's page level, and every warning is below its page.
"""

from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[2]
SHARED = ROOT / 'group_vars' / 'all'
THRESHOLDS = yaml.safe_load((SHARED / '38_monitoring_thresholds.yaml').read_text())
HEALTH = yaml.safe_load((SHARED / '40_health.yaml').read_text())
BESZEL = yaml.safe_load((SHARED / '50_beszel.yaml').read_text())


def _value(template):
    assert isinstance(template, str) and 'monitoring_thresholds' in template, template  # derived, not a literal
    return int(jinja2.Environment().from_string(template).render(**THRESHOLDS))


def test_settings_for_every_play_live_in_group_vars():
    """No link from group_vars/all into vars/configs: the folder a settings file is in says how it is loaded."""
    links = {p.name: p.resolve() for p in SHARED.iterdir() if p.is_symlink()}
    assert links and not [n for n, target in links.items() if (ROOT / 'vars' / 'configs') in target.parents]


def test_health_reads_the_set():
    t = THRESHOLDS['monitoring_thresholds']
    assert _value(HEALTH['health_disk_warn_pct']) == t['disk']['warn']
    assert _value(HEALTH['health_disk_crit_pct']) == t['disk']['page']
    assert _value(HEALTH['health_mem_warn_pct']) == t['memory']['warn']


def test_beszel_reads_the_set():
    t, alerts = THRESHOLDS['monitoring_thresholds'], BESZEL['beszel_alert_defaults']
    assert _value(alerts['Disk']['value']) == t['disk']['page']
    assert _value(alerts['Memory']['value']) == t['memory']['page']
    assert _value(alerts['CPU']['value']) == t['cpu']['page']
    assert _value(alerts['CPU']['min']) == t['cpu']['page_minutes']


def test_each_warning_is_below_its_page():
    t = THRESHOLDS['monitoring_thresholds']
    for name in ('disk', 'memory'):
        assert 0 < t[name]['warn'] < t[name]['page'] <= 100, name


def test_the_numbers_d19_decided():
    """D19 (2026-12-25): today's numbers, with health's disk critical moved from 90 to Beszel's 85."""
    assert THRESHOLDS['monitoring_thresholds'] == {
        'disk': {'warn': 80, 'page': 85}, 'memory': {'warn': 85, 'page': 90}, 'cpu': {'page': 95, 'page_minutes': 30}}

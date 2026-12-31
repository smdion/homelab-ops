"""Alerts say what happened (owner, 2026-12-29): no alert or log row may send the reader to the logs for the reason.

tasks/common/notify.yaml adds the failed step and its error on its own, so a detail names what was not done, or the reason.
"""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VAGUE = re.compile(r'(check|see)( the)? (semaphore|task) logs?', re.I)
BARE = re.compile(r"""value['"]?: .*['"]FAILED['"]""")


def _yaml_files():
    names = subprocess.run(['git', 'ls-files', '*.yaml'], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [ROOT / n for n in names.split() if (ROOT / n).exists()]


def _hits(pattern):
    return ['%s:%d' % (p.relative_to(ROOT), n) for p in _yaml_files()
            for n, line in enumerate(p.read_text().splitlines(), 1)
            if pattern.search(line) and not line.lstrip().startswith('#')]


def test_no_text_sends_the_reader_to_the_logs():
    assert _hits(VAGUE) == []


def test_no_alert_field_says_only_failed():
    assert _hits(BARE) == []


def test_only_a_downloaded_video_puts_a_link_on_the_title():
    """The one link of an alert is "View in Semaphore", to its own job (owner, 2026-12-29)."""
    assert [h.split(':')[0] for h in _hits(re.compile(r'\bdiscord_url:'))] == ['tasks/media/metube_sweep.yaml']


def test_the_patterns_find_the_old_texts():
    for text in ('check Semaphore logs', 'see Semaphore log', 'see the task log', 'check the Semaphore logs'):
        assert VAGUE.search(text), text
    assert BARE.search("""'value': 'FAILED' if item.failed else 'ok'""")

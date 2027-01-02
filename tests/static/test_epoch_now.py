"""No epoch from now(utc=true).timestamp().

Ansible's now(utc=true) returns a NAIVE datetime holding UTC, and Python's .timestamp() reads a naive datetime as
local time. On a controller that does not run in UTC (Semaphore runs TZ=America/Chicago) the epoch is off by the UTC
offset: CHECK 23b reported every PBS backup age 6 hours wrong. now().timestamp() is the correct epoch anywhere;
now(utc=true) stays fine for strftime() of a UTC time.
"""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BAD = re.compile(r"now\(\s*utc\s*=\s*[Tt]rue\s*\)\s*\.timestamp\(")
SCANNED = {'.yaml', '.yml', '.j2', '.py'}


def tracked():
    out = subprocess.run(['git', '-C', str(ROOT), 'ls-files'], capture_output=True, text=True, check=True).stdout
    return [ROOT / p for p in out.splitlines() if Path(p).suffix in SCANNED and not p.startswith(('future/', 'tests/'))]


def test_no_naive_utc_epoch():
    hits = []
    for path in tracked():
        if not path.is_file():
            continue
        for n, line in enumerate(path.read_text(errors='ignore').splitlines(), 1):
            if BAD.search(line):
                hits.append('%s:%d' % (path.relative_to(ROOT), n))
    assert not hits, 'now(utc=true).timestamp() gives a wrong epoch off UTC; use now().timestamp(): ' + ', '.join(hits)

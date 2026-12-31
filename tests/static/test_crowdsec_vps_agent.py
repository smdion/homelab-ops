"""crowdsec.vps_agent (plan E-PR2): what the VPS log processor reads, and its simulation flag.

Owner 2026-12-26: the VPS agent reads only the NPM logs SWAG never sees (the FreshJams proxy hosts 3 and 4, and NPM's
fallback / default-host logs). The proxy hosts that forward to SWAG must not be read here: SWAG's engine already sees
that traffic, and reading it twice halves the ban thresholds.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CROWDSEC = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'crowdsec_definitions.yaml').read_text())['crowdsec']
AGENT = CROWDSEC['vps_agent']
ALLOWED_PROXY_HOSTS = {3, 4}   # NPM proxy-host ids that do not forward to SWAG (FreshJams)


def files():
    return [f for a in AGENT['acquisitions'] for f in a['filenames']]


def test_only_logs_swag_never_sees():
    hosts = {int(m.group(1)) for f in files() for m in [re.search(r'proxy-host-(\d+)_access\.log$', f)] if m}
    assert hosts <= ALLOWED_PROXY_HOSTS, 'a proxy host that forwards to SWAG would be counted twice: %s' % hosts
    assert all('*' not in f for f in files()), 'no globs: a glob would pick up the SWAG-forwarded hosts'
    assert all(f.startswith('/var/log/npm/') for f in files())


def test_npm_parser_and_simulation_flag():
    assert all(a['type'] == 'nginx-proxy-manager' for a in AGENT['acquisitions'])
    assert isinstance(AGENT['simulation'], bool)


def test_agent_is_not_the_main_engine():
    assert AGENT['container'] != 'crowdsec'
    assert AGENT['machine_id'] != 'crowdsec'

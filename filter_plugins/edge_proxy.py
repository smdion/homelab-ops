"""NPM (the VPS edge proxy): proxy hosts and certificates against vars/configs/edge_proxy.yaml (plan PR 19 part b).

Report only. Used by deploy_edge_proxy.yaml Play 2; unit-tested in tests/filter_plugins/test_edge_proxy.py.

The proxy hosts hold domains (some of them not in the vault, e.g. the excluded FreshJams host's), so they are recorded
as a count plus a SHA-256 of their normalized settings, like the UniFi DNS records (filter_plugins/unifi_network.py):
ids, timestamps, the owner and NPM's `meta` (runtime state such as nginx_online / letsencrypt status) are dropped,
order is ignored. Certificates are checked by expiry only. The other NPM objects (redirection hosts, streams, 404
hosts, access lists) must stay empty unless edge_proxy_npm.expected_counts says otherwise.

Usage (Ansible):
    {{ edge_proxy_npm | npm_report(live, now_epoch) }}
      live = {proxy-hosts, certificates, redirection-hosts, streams, dead-hosts, access-lists}: API answers
    {{ 'proxy-hosts' | npm_fingerprint(proxy_hosts) }}
"""

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone

VOLATILE = ('id', 'created_on', 'modified_on', 'owner_user_id', 'meta', 'owner')


def _rows(value):
    if isinstance(value, str):
        value = json.loads(value) if value.strip() else []
    return [v for v in (value or []) if isinstance(v, Mapping)]


def _clean(value):
    if isinstance(value, Mapping):
        return {k: _clean(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def npm_fingerprint(section, rows):
    rows = sorted((_clean(r) for r in _rows(rows)), key=lambda r: json.dumps(r, sort_keys=True))
    return {'count': len(rows), 'sha256': hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()}


def _epoch(text):
    """NPM's expires_on: 'YYYY-MM-DD HH:MM:SS' (UTC)."""
    try:
        return datetime.strptime(str(text)[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def npm_report(desired, live, now_epoch):
    desired = desired if isinstance(desired, Mapping) else {}
    live = live or {}
    findings = []
    have = npm_fingerprint('proxy-hosts', live.get('proxy-hosts'))
    want = desired.get('proxy_hosts') or {}
    if int(want.get('count', -1)) != have['count'] or str(want.get('sha256')) != have['sha256']:
        findings.append('proxy hosts: changed in NPM (count %s, want %s; record sha256 %s after checking it in the '
                        'NPM UI)' % (have['count'], want.get('count'), have['sha256']))
    for section, count in (desired.get('expected_counts') or {}).items():
        n = len(_rows(live.get(section)))
        if n != int(count):
            findings.append('%s: %s in NPM (want %s)' % (section, n, count))
    warn_days = int(desired.get('cert_warn_days', 21))
    certs = []
    for c in _rows(live.get('certificates')):
        exp = _epoch(c.get('expires_on'))
        days = None if exp is None else int((exp - float(now_epoch)) // 86400)
        certs.append({'id': c.get('id'), 'days_left': days})
        if days is None:
            findings.append('certificate %s: expiry unreadable (%s)' % (c.get('id'), c.get('expires_on')))
        elif days < warn_days:
            findings.append('certificate %s (%s): expires in %s day(s) (warn below %s)' % (
                c.get('id'), c.get('provider'), days, warn_days))
    return {'in_sync': not findings, 'findings': findings, 'proxy_hosts': have,
            'certificates': sorted(certs, key=lambda c: (c['days_left'] is None, c['days_left'] or 0))}


class FilterModule:
    def filters(self):
        return {'npm_report': npm_report, 'npm_fingerprint': npm_fingerprint}

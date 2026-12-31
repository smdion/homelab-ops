"""Healthchecks.io drift (plan O9): the live checks against vars/configs/records/healthchecks.yaml.

Used by tasks/monitoring/healthchecks_check.yaml; unit-tested in tests/filter_plugins/test_healthchecks.py.

Usage (Ansible):
    {{ response.json.checks | healthchecks_drift(healthchecks_checks) }}   ['<label>: <what differs>', ...]
"""

import hashlib
import re

from ansible.errors import AnsibleFilterError

UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)


def unique_key(ping_url):
    """The API's unique_key for a ping URL: sha1 of the first 16 hex digits of its UUID. None without a UUID."""
    match = UUID.search(str(ping_url or ''))
    if not match:
        return None
    return hashlib.sha1(match.group().replace('-', '').lower()[:16].encode(), usedforsecurity=False).hexdigest()


def healthchecks_drift(live, desired):
    """One line per difference. Never contains a ping URL: whoever has it can ping the check."""
    if not isinstance(live, list):
        raise AnsibleFilterError('healthchecks_drift: the API answer holds no list of checks')
    by_key = {c.get('unique_key'): c for c in live}
    out = []
    for item in desired:
        label = item['label']
        key = unique_key(item['ping_url'])
        if key is None:
            out.append('%s: no ping URL in the vault' % label)
            continue
        check = by_key.get(key)
        if check is None:
            out.append('%s: no check on Healthchecks.io has the ping URL from the vault' % label)
            continue
        if check.get('status') == 'paused':
            out.append('%s: paused' % label)
        for field, want in item['want'].items():
            have = check.get(field)
            if str(have) != str(want):
                out.append('%s: %s is %s, want %s' % (label, field, have, want))
    return out


class FilterModule:
    def filters(self):
        return {'healthchecks_drift': healthchecks_drift}

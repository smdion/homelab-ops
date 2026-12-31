"""Authentik's live configuration fingerprints against vars/configs/records/authentik.yaml.

Used by tasks/monitoring/authentik_check.yaml; unit-tested in tests/unit/test_authentik_report.py.

Usage (Ansible):
    {{ result.stdout | authentik_report(authentik_sections) }}
      {drift: ['<section>: <what differs>', ...], changes: [...], record: {<section>: {count, sha256}} (the drifted ones)}
"""

import json

from ansible.errors import AnsibleFilterError

MARKER = 'AUTHENTIK_REPORT '


def authentik_report(stdout, desired):
    line = next((x for x in reversed(str(stdout).splitlines()) if x.startswith(MARKER)), None)
    if line is None:
        raise AnsibleFilterError('authentik_report: no report in the output of files/authentik/authentik_fingerprint.py')
    live = json.loads(line[len(MARKER):])
    drift, record = [], {}
    for name, have in live['sections'].items():
        want = desired.get(name) or {}
        if have == {'count': want.get('count'), 'sha256': want.get('sha256')}:
            continue
        record[name] = have
        if have['count'] == want.get('count'):
            drift.append('%s: changed (still %s)' % (name, have['count']))
        else:
            drift.append('%s: %s, recorded %s' % (name, have['count'], want.get('count', 'nothing')))
    drift += ['%s: recorded, but the report has no such section' % name for name in desired if name not in live['sections']]
    return {'drift': drift, 'changes': live['changes'], 'record': record}


class FilterModule:
    def filters(self):
        return {'authentik_report': authentik_report}

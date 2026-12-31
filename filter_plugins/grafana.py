"""Grafana file provisioning (plan O6): the dashboard to provision, and the checks after a deploy.

Used by vars/configs/apps/grafana.yaml and tasks/config/grafana_check.yaml; unit-tested in tests/filter_plugins/test_grafana.py.

Usage (Ansible):
    {{ dashboard | grafana_dashboard(warn_days, crit_days) }}   the JSON to write, backup colours set
    {{ dashboard | grafana_query_body(uid) }}                   /api/ds/query body with every panel query
    {{ response | grafana_query_errors(dashboard) }}            ['<panel title>: <error>', ...]
    {{ live | grafana_provision_drift(dashboard) }}             ['<what differs from the file>', ...]
"""

import copy
import re

from ansible.errors import AnsibleFilterError

BACKUP_PANEL = 'Last Successful Backup per Host'
BACKUP_FIELD = 'days_ago'
VOLATILE = ('id', 'version')


def _panels(panels):
    for p in panels or []:
        yield p
        yield from _panels(p.get('panels'))


def grafana_dashboard(dashboard, warn_days, crit_days):
    """Set the backup panel's colour steps. Raises when a UI export moved or renamed them, instead of skipping it."""
    warn, crit = int(warn_days), int(crit_days)
    if not 0 < warn < crit:
        raise AnsibleFilterError('grafana_dashboard: want 0 < warn < crit, got %s and %s' % (warn, crit))
    out = copy.deepcopy(dashboard)
    out.pop('id', None)
    found = [prop
             for p in _panels(out.get('panels')) if p.get('title') == BACKUP_PANEL
             for o in p.get('fieldConfig', {}).get('overrides', [])
             if o.get('matcher', {}).get('options') == BACKUP_FIELD
             for prop in o.get('properties', []) if prop.get('id') == 'thresholds']
    if len(found) != 1:
        raise AnsibleFilterError('grafana_dashboard: want one "%s" thresholds override on panel "%s", found %d'
                                 % (BACKUP_FIELD, BACKUP_PANEL, len(found)))
    found[0]['value'] = {'mode': 'absolute', 'steps': [{'color': 'green', 'value': 0},
                                                       {'color': 'yellow', 'value': warn},
                                                       {'color': 'red', 'value': crit}]}
    return out


def _targets(dashboard):
    for p in _panels(dashboard.get('panels')):
        for t in p.get('targets') or []:
            if t.get('rawSql'):
                yield 'P%s_%s' % (p['id'], t.get('refId', 'A')), p.get('title', ''), t


def grafana_query_body(dashboard, uid):
    """Every panel query in one request, each dashboard variable replaced by a quoted literal.

    The literal matches no row. It is there because MariaDB refuses a view column compared with a literal of another
    collation (Error 1271), which only a query through Grafana's own connection shows.
    """
    names = [v['name'] for v in dashboard.get('templating', {}).get('list', []) if v.get('type') == 'query']
    pattern = re.compile(r'\$(?:\{(%s)(?::\w+)?\}|(%s)\b)' % ('|'.join(names), '|'.join(names))) if names else None
    queries = []
    for ref, _title, t in _targets(dashboard):
        sql = pattern.sub("'-'", t['rawSql']) if pattern else t['rawSql']
        queries.append({'refId': ref, 'datasource': {'type': 'mysql', 'uid': uid}, 'format': 'table',
                        'rawQuery': True, 'rawSql': sql, 'intervalMs': 60000, 'maxDataPoints': 100})
    return {'from': 'now-1h', 'to': 'now', 'queries': queries}


def grafana_query_errors(response, dashboard):
    results = (response or {}).get('results') or {}
    errors = []
    for ref, title, _t in _targets(dashboard):
        r = results.get(ref)
        if r is None:
            errors.append('%s: no answer' % title)
        elif r.get('error') or int(r.get('status', 200)) != 200:
            errors.append('%s: %s' % (title, r.get('error') or 'status %s' % r.get('status')))
    return errors


def grafana_provision_drift(live, dashboard):
    """live = GET /api/dashboards/uid/<uid>. Empty when it is provisioned and equal to the file."""
    live = live or {}
    have = live.get('dashboard') or {}
    drift = [] if live.get('meta', {}).get('provisioned') else ['the dashboard is not provisioned']
    keys = (set(have) | set(dashboard)) - set(VOLATILE)
    return drift + ['%s differs' % k for k in sorted(keys) if have.get(k) != dashboard.get(k)]


class FilterModule:
    def filters(self):
        return {'grafana_dashboard': grafana_dashboard, 'grafana_query_body': grafana_query_body,
                'grafana_query_errors': grafana_query_errors, 'grafana_provision_drift': grafana_provision_drift}

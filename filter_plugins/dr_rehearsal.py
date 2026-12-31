"""DR rehearsal helpers (plan §6 / B-DR; owner decisions D30, D31).

- test_egress_findings: judge the test-VLAN egress probes of tasks/vm/test_egress_report.yaml (D30 allow-list).
- stale_proofs: the Python twin of the `stale_proof` source in templates/attention/attention.sql.j2: the latest
  SUCCESS of each rehearsal proof (restores rows of the rehearsal operations) older than the threshold. Used by the
  tests to pin the view's rule, the same way tests/static/test_attention_clear.py mirrors the other sources.
"""

from datetime import datetime, timedelta


def test_egress_findings(enforced, domains, rcs, deny_host, deny_rc):
    """Judge egress probes. rc 0 = reachable. Returns {'summary', 'errors', 'warnings'}.

    Enforced: every allow-listed registry must answer (a restore pulls images) and the deny host must NOT (else the
    allow-list is open: an isolation breach). Not enforced yet: the same facts are only warnings, so the report shows
    what the policy will change without failing today's runs.
    """
    unreachable = [d for d, rc in zip(domains, rcs) if int(rc) != 0]
    deny_open = int(deny_rc) == 0
    problems = []
    if unreachable:
        problems.append('registries unreachable from the test VLAN: %s' % ', '.join(unreachable))
    if deny_open:
        problems.append('%s is reachable: outbound traffic is NOT limited to the allow-list' % deny_host)
    state = 'enforced' if enforced else 'NOT enforced yet (D30 policies not created, test_network.yaml)'
    summary = 'egress allow-list %s: %d/%d registries reachable, %s %s' % (
        state, len(domains) - len(unreachable), len(domains), deny_host, 'reachable' if deny_open else 'blocked')
    if enforced:
        return {'summary': summary, 'errors': problems, 'warnings': []}
    return {'summary': summary, 'errors': [], 'warnings': problems}


def _ts(value):
    if isinstance(value, datetime):
        return value
    return datetime.strptime(str(value)[:19], '%Y-%m-%d %H:%M:%S')


def stale_proofs(rows, operations, now, days):
    """Twin of the stale_proof SQL: rows = restores rows (application, operation, status, timestamp).

    For each (application, operation) of a rehearsal operation, the latest SUCCESS is the proof. An item when that
    latest success is older than `days`. A pair that never succeeded is not an item (nothing proven yet: a failed run
    is failed_restore, a run that never happens is stale_schedule while its schedule is active). A newer success
    clears it. Returns a sorted list of {'item', 'age_days'}.
    """
    now, cutoff = _ts(now), _ts(now) - timedelta(days=int(days))
    latest = {}
    for r in rows:
        if r.get('operation') not in operations or r.get('status') != 'success':
            continue
        key = (r['application'], r['operation'])
        ts = _ts(r['timestamp'])
        if key not in latest or ts > latest[key]:
            latest[key] = ts
    out = [{'item': '%s %s' % k, 'age_days': (now - ts).days} for k, ts in latest.items() if ts < cutoff]
    return sorted(out, key=lambda x: x['item'])


class FilterModule:
    def filters(self):
        return {'test_egress_findings': test_egress_findings}   # stale_proofs is for the tests only

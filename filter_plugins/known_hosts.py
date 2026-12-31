"""SSH known_hosts filters for tasks/host/known_hosts.yaml. Unit-tested in tests/filter_plugins/test_known_hosts.py.

Usage (Ansible):
    {{ _keyscan_results.results | keyscan_report(hostvars) }}
    {{ groups['all'] | known_hosts_complete(hostvars) }}
"""

_DROPPED = '#DROPPED '


def _var(hostvars, host, name, default=None):
    """One variable of a host, or the default when the host or the variable does not exist."""
    try:
        return hostvars[host][name]
    except (KeyError, TypeError):
        return default


def keyscan_report(results, hostvars):
    """What one host learned from files/ssh/ssh_keyscan.sh about every target (its header has the output format).

    results -- the registered loop results, item = the target. One without stdout_lines did not run and is ignored.

    Returns
      lines   -- the known_hosts lines: each key under the target's short name, its inventory name and its address
      failed  -- targets that gave no key at all: off, or on another network (the VPS and the LAN)
      partial -- "<target> (no rsa/ecdsa)": those key types never got a banner, so only part of its keys is known
    """
    report = {'lines': [], 'failed': [], 'partial': []}
    for result in results or []:
        if result.get('stdout_lines') is None:
            continue
        target, output = result['item'], [line for line in result['stdout_lines'] if line]
        keys = [line.split() for line in output if not line.startswith('#')]
        if not keys:
            report['failed'].append(target)
            continue
        names = list(dict.fromkeys([target.split('.')[0], target, _var(hostvars, target, 'ansible_host', target)]))
        report['lines'] += ['%s %s %s' % (name, key[1], key[2]) for key in keys if len(key) >= 3 for name in names]
        dropped = [line.removeprefix(_DROPPED) for line in output if line.startswith(_DROPPED)]
        if dropped:
            report['partial'].append('%s (no %s)' % (target, '/'.join(dropped)))
    return report


def known_hosts_complete(hosts, hostvars):
    """The targets every synced host now has all keys of, or [] when that is not certain.

    A host took part when it has _known_hosts_targets. One that failed, was unreachable, or never got to its report
    (_keyscan) holds an unknown set of keys, so then nothing counts as complete.
    """
    targets, incomplete = [], set()
    for host in hosts:
        wanted = _var(hostvars, host, '_known_hosts_targets')
        if wanted is None:
            continue
        report = _var(hostvars, host, '_keyscan')
        scans = (_var(hostvars, host, '_keyscan_results') or {}).get('results') or []
        facts = _var(hostvars, host, 'ansible_facts') or {}
        if (_var(hostvars, host, 'maintenance_failed', True) or facts.get('user_id') is None or report is None
                or any(scan.get('unreachable') for scan in scans)):
            return []
        targets += wanted
        incomplete.update(report['failed'])
        incomplete.update(entry.split(' (')[0] for entry in report['partial'])
    return [target for target in dict.fromkeys(targets) if target not in incomplete]


class FilterModule(object):
    def filters(self):
        return {
            'keyscan_report': keyscan_report,
            'known_hosts_complete': known_hosts_complete,
        }

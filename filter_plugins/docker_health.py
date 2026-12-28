"""maintain_health CHECK 14: which containers that SHOULD be running on a Docker host are not, and the row for it.

A twice-daily audit, not live monitoring: live crash and out-of-memory alerts come from Dozzle (homelab-docs
infrastructure/monitoring.md). Unit-tested in tests/filter_plugins/test_docker_health.py.

What should run:
  compose host  every service of every assigned stack whose restart policy is always / unless-stopped
                (`docker compose config` already drops services whose profile is not active on that host)
  unRAID host   the declared containers, plus any existing container with restart always / unless-stopped

Usage (Ansible):
    {{ _dk_ps.stdout_lines | docker_not_running(_dk_restart.stdout_lines, _dk_stacks.results, declared, exclude, host) }}
    {{ docker_stopped | docker_health_row(docker_unhealthy) }}
"""

import json

_RESTARTING = ('always', 'unless-stopped')
_SHOWN_IN_VALUE, _SHOWN_IN_DETAIL = 5, 10


def expected_containers(stacks, declared, restart):
    """Names that should be running on one host (lower-cased name -> display name).

    stacks   -- {stack: parsed compose config}
    declared -- container names
    restart  -- {existing container: restart policy}
    """
    want = {}
    for stack, config in stacks.items():
        project = config.get('name') or stack
        for service, spec in (config.get('services') or {}).items():
            if spec.get('restart') in _RESTARTING:
                name = spec.get('container_name') or '%s-%s-1' % (project, service)
                want[name.lower()] = name
    for name in declared:
        want[name.lower()] = name
    for name, policy in restart.items():
        if policy in _RESTARTING:
            want.setdefault(name.lower(), name)
    return want


def _excluded(exclude, host):
    """health_docker_exclude for one host: "<container>" counts everywhere, "<host>/<container>" on that host."""
    split = [entry.rpartition('/') for entry in exclude or []]
    return {name.lower() for where, _, name in split if where in ('', host)}


def docker_not_running(ps, restart, stack_results=(), declared=(), exclude=(), host=''):
    """["<container> (missing)", "<container> (exited)", ..., "stack <name> (unreadable)"].

    ps            -- lines of docker ps -a --format '{{json .}}'
    restart       -- lines "<container>=<restart policy>"
    stack_results -- the looped `docker compose config --format json` results (item = the stack). One that failed is
                     reported as unreadable; one that did not run is ignored.
    """
    present = {}
    for container in map(json.loads, ps):
        for name in (container.get('Names') or '').split(','):
            present[name.lower()] = (container.get('State') or 'unknown').lower()
    stacks, unreadable = {}, []
    for result in stack_results or []:
        if result.get('rc', 0) != 0:
            unreadable.append('stack %s (unreadable)' % result['item'])
        if (result.get('stdout') or '').strip():
            stacks[result['item']] = json.loads(result['stdout'])
    policies = dict(line.split('=', 1) for line in restart if '=' in line)
    skip = _excluded(exclude, host)
    states = [(name, present.get(low, 'missing'))
              for low, name in sorted(expected_containers(stacks, declared or [], policies).items()) if low not in skip]
    return ['%s (%s)' % (name, state) for name, state in states if state != 'running'] + unreadable


def docker_health_row(stopped, unhealthy):
    """The docker_health row. `parts` is for who pages (health.py health_paged_issues): Beszel owns the unhealthy part
    where its agent runs, containers that are not running stay with health."""
    parts = []
    for part, label, names in (('stopped', 'not running', stopped), ('unhealthy', 'unhealthy', unhealthy)):
        parts.append({
            'part': part,
            'status': 'critical' if names else 'ok',
            'value': '%s %s' % (', '.join(names[:_SHOWN_IN_VALUE]), label) if names else '',
            'detail': '%d %s: %s' % (len(names), label, ', '.join(names[:_SHOWN_IN_DETAIL])) if names else ''})
    bad = [p for p in parts if p['status'] != 'ok']
    return {'check_name': 'docker_health', 'status': 'critical' if bad else 'ok',
            'value': ', '.join(p['value'] for p in bad) or 'ok', 'detail': ' | '.join(p['detail'] for p in bad),
            'parts': parts}


class FilterModule(object):
    def filters(self):
        return {
            'docker_not_running': docker_not_running,
            'docker_health_row': docker_health_row,
        }

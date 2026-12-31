"""Does the chosen stack or role run on any machine of this run?

tasks/common/resolve_scope.yaml leaves out every host that does not have the chosen stack or role. When that is all of
them (a typo, or a stack on a machine this run leaves out) nothing happens, and Ansible calls that a success.

Pure Python with no Ansible imports.

Usage (Ansible):
    {{ ansible_play_hosts_all | scope_miss(hostvars, groups['docker_stacks'], stack, role) }}
    {{ ansible_play_hosts_all | container_miss(hostvars, unraid_update_containers, unraid_container) }}
  ->  '' when at least one host fits, else the sentence that says why none does
"""


def _short(hosts):
    return ', '.join(sorted(h.split('.')[0] for h in hosts))


def scope_miss(play_hosts, hostvars, docker_hosts, stack=None, role=None):
    """stack/role: None = not chosen. A host outside docker_hosts is never left out by the choice, so it always fits."""
    docker_hosts = list(docker_hosts or [])

    def has(host):
        return ((stack is None or stack in (hostvars[host].get('host_stacks') or []))
                and (role is None or hostvars[host].get('host_key') == role))

    if (stack is None and role is None) or any(h not in docker_hosts or has(h) for h in play_hosts):
        return ''
    chosen = ' and '.join(['%s %r' % (kind, str(value)) for kind, value in (('stack', stack), ('role', role))
                           if value is not None])
    elsewhere = [h for h in docker_hosts if has(h)]
    if elsewhere:
        return ('Nothing was done: %s belongs to %s, and this run leaves that machine out. It covers: %s.'
                % (chosen, _short(elsewhere), _short(play_hosts) or 'no machine with Docker stacks'))
    known = sorted({name for h in docker_hosts for name in
                    ((hostvars[h].get('host_stacks') or []) if role is None else [hostvars[h].get('host_key')]) if name})
    return ('Nothing was done: no machine has %s. There %s: %s.'
            % (chosen, 'are the stacks' if role is None else 'are the roles', ', '.join(known)))


def container_miss(play_hosts, hostvars, catalog, container):
    """The same question for one unRAID container. catalog: unraid_update_containers, {host key: [container names]}."""
    where = [key for key, names in (catalog or {}).items() if container in names]
    if any(hostvars[h].get('host_key') in where for h in play_hosts):
        return ''
    if where:
        return ('Nothing was done: container %r runs on %s, and this run leaves that machine out. It covers: %s.'
                % (str(container), ', '.join(sorted(where)), _short(play_hosts)))
    known = sorted({name for names in (catalog or {}).values() for name in names}, key=str.lower)
    return ('Nothing was done: no unRAID server has a container %r that this job may update. There are: %s.'
            % (str(container), ', '.join(known)))


class FilterModule:
    def filters(self):
        return {'scope_miss': scope_miss, 'container_miss': container_miss}

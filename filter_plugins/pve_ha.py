"""Proxmox VE HA filters for the cluster-node reboot in update_systems.yaml (tasks/update/reboot.yaml).

ha_migration_blockers reads the list `pvesh get /cluster/ha/status/current --output-format json` returns
(API path GET /cluster/ha/status/current; one object per quorum / master / lrm / service entry, keyed by
`type`). Only `type == "service"` entries matter: `sid` (vm:100), `node` (the node the service is on now),
`state` (the HA manager's state for it: started, stopped, migrate, relocate, request_stop, fence, recovery,
freeze, error, ...) and `request_state` (what the config asks for).

A node may only reboot once maintenance mode has moved every running HA service off it and no migration is
still in flight anywhere in the cluster. A service that is not running (stopped, error, disabled) does not
hold the reboot back: there is nothing to keep alive.

Pure Python with no Ansible imports (tests/filter_plugins/test_pve_ha.py).

Usage (Ansible):
    {{ _ha_status.stdout | from_json | ha_migration_blockers(ansible_facts.hostname) }}
"""

# States in which a service is moving between nodes.
MOVING_STATES = ('migrate', 'relocate')
# States in which a service is not running, so leaving it on the rebooting node is harmless.
IDLE_STATES = ('stopped', 'error', 'disabled')


def ha_migration_blockers(status, node):
    """The HA services that must settle before `node` reboots: ["vm:100@node=state", ...], sorted.

    status -- the parsed /cluster/ha/status/current list
    node   -- the short hostname of the node going into maintenance

    A service blocks when it is still on `node` in any running or transitional state, or when it is migrating or
    relocating anywhere (its `node` stays the source until the move finishes). An unexpected shape (not a list,
    entries that are not objects) raises, so the caller's wait treats it as "not settled yet".
    """
    if not isinstance(status, list):
        raise TypeError('HA status must be a list, got %s' % type(status).__name__)
    blockers = []
    for entry in status:
        if not isinstance(entry, dict):
            raise TypeError('HA status entry must be an object, got %s' % type(entry).__name__)
        if entry.get('type') != 'service':
            continue
        state = str(entry.get('state', '?'))
        on_node = entry.get('node') == node
        if state in MOVING_STATES or (on_node and state not in IDLE_STATES):
            blockers.append('%s@%s=%s' % (entry.get('sid', entry.get('id', '?')), entry.get('node', '?'), state))
    return sorted(blockers)


class FilterModule(object):
    def filters(self):
        return {
            'ha_migration_blockers': ha_migration_blockers,
        }

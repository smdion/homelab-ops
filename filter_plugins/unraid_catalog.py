"""The unRAID container catalog (vars/definitions/unraid_container_definitions.yaml), by host and by label.

Plan PR 20a (homelab-docs tasks/repo-structure-proposal.md 1.4 and 1.6). Used by scripts/gen_definitions.py, which
writes the lists the playbooks read as plain data, and by scripts/check_container_catalog.py. The lists are generated,
not computed at run time: a run-time expression that fails behind a `default([])` would turn into an empty exclude
list, and the appdata backup would then stop the Semaphore container that is running it.
"""

import copy


def container_name(key, entry):
    """The live container name, by the rule compose.j2 uses."""
    compose = entry.get('compose') or {}
    service = compose.get('service_name') or key.replace('_', '-')
    return compose.get('container_name') or service


def label_is(entry, label, value):
    labels = (entry.get('compose') or {}).get('labels') or {}
    return str(labels.get(label, '')).strip().lower() == value


def host_entries(stacks, containers):
    """{catalog key: entry} for the containers of these stacks, in catalog order."""
    return {k: e for k, e in (containers or {}).items() if e.get('stack') in (stacks or [])}


def presence_names(stacks, containers):
    """The containers a host must be running (unraid_containers): all but homelab.presence: "false"."""
    return [container_name(k, e) for k, e in host_entries(stacks, containers).items()
            if not label_is(e, 'homelab.presence', 'false')]


def names_with_label(containers, label):
    """Sorted, unique names of the containers whose label is "true"."""
    return sorted({container_name(k, e) for k, e in (containers or {}).items() if label_is(e, label, 'true')})


def with_unraid_containers(resolved_model, containers):
    """The host model with unraid_host.containers filled in from each unRAID host's stacks."""
    model = copy.deepcopy(resolved_model)
    for entry in model.get('hosts', {}).values():
        block = entry.get('unraid_host')
        if block is not None:
            block['containers'] = presence_names(block.get('stacks'), containers)
    return model


class FilterModule:
    def filters(self):
        return {}   # Python helpers only

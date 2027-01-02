"""The inventory, read from the host model instead of a hand-kept file (plan PR 8).

An inventory source for it is a file inventory.yaml with one line: `plugin: homelab_definitions`. The rules are in
filter_plugins/inventory_model.py.

Every host of the model also carries its own entry (roadmap V2), so a play reads what is true for the host it runs on
instead of looking the host up in the global lists:
  host_key         its key in hosts.yaml (core, bgw_syslog, ...)
  host_definition  its entry as in vm_definitions / host_definitions (all_definitions[host_key])
  host_stacks      its Docker stacks in deploy order, [] for none
  host_vip         its entry in vip_definitions, {} for none
localhost and hosts added at run time have none of the four from here; group_vars/all gives them empty ones.

The global lists come from here as well, as variables of the group `all`: every name in NAMES and WITH_DOMAINS of
filter_plugins/definitions.py (vm_definitions, container_definitions, host_roles, ...), worked out from hosts.yaml and the
stack files at every load.

It also switches check mode on for a run with dry_run=yes, the "Dry run" field of every job's form in Semaphore. The
inventory is the last thing Ansible reads before it looks at check mode, so such a run is exactly one with --check.
callback_plugins/dry_run.py stops the run if that ever changes.
"""

import importlib.util
import os

from ansible import context
from ansible.errors import AnsibleParserError
from ansible.plugins.inventory import BaseInventoryPlugin
from ansible.template import trust_as_template
from ansible.utils.context_objects import CLIArgs
from ansible.utils.vars import load_extra_vars

DOCUMENTATION = r'''
name: homelab_definitions
short_description: Hosts, groups and definitions from vars/definitions/hosts.yaml and vars/definitions/stacks/
description:
  - Builds every host, group and managed connection variable from the host model.
  - Gives every play the definitions made from the host model and the stack files, which are in C(stacks/) beside it.
  - The two domains come from the vault, so the vault password is needed to load the inventory.
options:
  plugin:
    description: Must be C(homelab_definitions).
    required: true
    choices: [homelab_definitions]
  definitions:
    description: The host model, relative to the inventory file.
    default: vars/definitions/hosts.yaml
  secrets:
    description: The file that holds the two domains, relative to the inventory file.
    default: vars/secrets.yaml
'''

DOMAINS = ('vault_vm_search_domain', 'vault_domain_ext')


def _code(name):
    """A module of filter_plugins/, by path: the folder is not on Python's path here."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'filter_plugins', name + '.py')
    spec = importlib.util.spec_from_file_location('homelab_' + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _trusted(value):
    """Every string marked as a template: the views build some new ones (vm_hostname) from the model's own text."""
    if isinstance(value, dict):
        return {k: _trusted(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_trusted(v) for v in value]
    return trust_as_template(value) if isinstance(value, str) else value


def _own_entries(views):
    """{key in hosts.yaml: its host_* variables}."""
    return {key: _trusted({'host_key': key, 'host_definition': entry, 'host_stacks': entry.get('stacks') or [],
                           'host_vip': views['vip_definitions'].get(key) or {}})
            for key, entry in views['all_definitions'].items()}


class InventoryModule(BaseInventoryPlugin):
    NAME = 'homelab_definitions'

    def verify_file(self, path):
        return super().verify_file(path) and path.endswith(('inventory.yaml', 'inventory.yml'))

    def parse(self, inventory, loader, path, cache=True):
        super().parse(inventory, loader, path, cache)
        if load_extra_vars(loader).get('dry_run') == 'yes':
            context.CLIARGS = CLIArgs({**context.CLIARGS, 'check': True})
        self._read_config_data(path)
        base = os.path.dirname(os.path.abspath(path))
        secrets = loader.load_from_file(os.path.join(base, self.get_option('secrets'))) or {}
        missing = [name for name in DOMAINS if not isinstance(secrets.get(name), str) or not secrets.get(name)]
        if missing:
            raise AnsibleParserError('homelab_definitions: %s missing in %s' % (', '.join(missing), self.get_option('secrets')))
        # trusted_as_template: as Ansible's own yaml inventory plugin loads its file; this one is ours too.
        model = (loader.load_from_file(os.path.join(base, self.get_option('definitions')), trusted_as_template=True)
                 or {}).get('host_model')
        definitions = _code('definitions')
        try:
            model = definitions.dv.resolve_profiles(model)
            built = _code('inventory_model').build_inventory(model, *(str(secrets[name]) for name in DOMAINS))
            if not built['hosts']:
                raise AnsibleParserError('homelab_definitions: no hosts in %s' % self.get_option('definitions'))
            stacks = definitions.stack_files(base, lambda file: loader.load_from_file(file, trusted_as_template=True))
            views = definitions.build_views(model, definitions.join_stacks(stacks, model['hosts']),
                                            *(str(secrets[name]) for name in DOMAINS))
            entries = _own_entries(views)
        except (KeyError, TypeError, ValueError) as e:
            raise AnsibleParserError('homelab_definitions: %s: %s' % (self.get_option('definitions'), e)) from e

        for name in definitions.NAMES + definitions.WITH_DOMAINS:
            inventory.set_variable('all', name, _trusted(views[name]))
        for group in list(built['groups']) + list(built['children']):
            inventory.add_group(group)
        for host, hostvars in built['hosts'].items():
            inventory.add_host(host)
            for name, value in {**entries.get(built['keys'].get(host), {}), **hostvars}.items():
                inventory.set_variable(host, name, value)
        for group, hosts in built['groups'].items():
            for host in hosts:
                inventory.add_child(group, host)
        for group, children in built['children'].items():
            for child in children:
                inventory.add_child(group, child)

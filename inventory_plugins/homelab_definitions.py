"""The inventory, read from the host model instead of a hand-kept file (plan PR 8).

An inventory source for it is a file inventory.yaml with one line: `plugin: homelab_definitions`. The rules are in
filter_plugins/inventory_model.py, which scripts/gen_inventory.py and health CHECK 40 use too.
"""

import importlib.util
import os

from ansible.errors import AnsibleParserError
from ansible.plugins.inventory import BaseInventoryPlugin

DOCUMENTATION = r'''
name: homelab_definitions
short_description: Hosts and groups from vars/definitions/hosts.yaml
description:
  - Builds every host, group and managed connection variable from the host model.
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


def _model_code():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'filter_plugins', 'inventory_model.py')
    spec = importlib.util.spec_from_file_location('homelab_inventory_model', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InventoryModule(BaseInventoryPlugin):
    NAME = 'homelab_definitions'

    def verify_file(self, path):
        return super().verify_file(path) and path.endswith(('inventory.yaml', 'inventory.yml'))

    def parse(self, inventory, loader, path, cache=True):
        super().parse(inventory, loader, path, cache)
        self._read_config_data(path)
        base = os.path.dirname(os.path.abspath(path))
        secrets = loader.load_from_file(os.path.join(base, self.get_option('secrets'))) or {}
        missing = [name for name in DOMAINS if not isinstance(secrets.get(name), str) or not secrets.get(name)]
        if missing:
            raise AnsibleParserError('homelab_definitions: %s missing in %s' % (', '.join(missing), self.get_option('secrets')))
        # trusted_as_template: as Ansible's own yaml inventory plugin loads its file; this one is ours too.
        model = (loader.load_from_file(os.path.join(base, self.get_option('definitions')), trusted_as_template=True)
                 or {}).get('host_model')
        try:
            built = _model_code().build_inventory(model, *(str(secrets[name]) for name in DOMAINS))
        except (KeyError, TypeError, ValueError) as e:
            raise AnsibleParserError('homelab_definitions: %s: %s' % (self.get_option('definitions'), e)) from e
        if not built['hosts']:
            raise AnsibleParserError('homelab_definitions: no hosts in %s' % self.get_option('definitions'))

        for group in list(built['groups']) + list(built['children']):
            inventory.add_group(group)
        for host, hostvars in built['hosts'].items():
            inventory.add_host(host)
            for name, value in hostvars.items():
                inventory.set_variable(host, name, value)
        for group, hosts in built['groups'].items():
            for host in hosts:
                inventory.add_child(group, host)
        for group, children in built['children'].items():
            for child in children:
                inventory.add_child(group, child)

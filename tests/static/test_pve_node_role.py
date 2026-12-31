"""roles/pve_node (roadmap PR 14a): each kind of Proxmox machine gets its own parts and no others.

group_vars/proxmox.yaml picks the product from the inventory groups. A cluster node also takes part in the VIP and has Ceph
disks; the backup server gets no repository change, because it has its own.
"""

from pathlib import Path

import jinja2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / 'roles/pve_node'


def parts(groups):
    env = jinja2.Environment()
    env.filters['intersect'] = lambda a, b: [x for x in a if x in b]
    inputs = yaml.safe_load((ROOT / 'group_vars/proxmox.yaml').read_text())
    given = {k: env.from_string(str(v)).render(group_names=groups, ansible_facts={'distribution_release': 'trixie'}).strip()
             for k, v in inputs.items() if k.startswith('pve_node_') and k != 'pve_node_offline_cpus'}
    given['pve_node_cluster'] = given['pve_node_cluster'] == 'True'
    # pve_definitions holds the Proxmox VE machines (filter_plugins/definitions_views.py)
    given |= {'inventory_hostname': 'x.example', 'pve_definitions': {'x': {}} if given['pve_node_product'] == 'pve' else {}}
    out = []
    for task in yaml.safe_load((ROOT / 'roles/pve_node/tasks/main.yaml').read_text()):
        if env.compile_expression(task.get('when', 'true'))(**given):
            role = task.get('ansible.builtin.include_role')
            out.append(role['name'] if role else task['ansible.builtin.include_tasks'])
    return out


@pytest.mark.parametrize('groups,want', [
    (['proxmox', 'pve'],
     ['repos.yaml', 'vip', 'base', 'offline_cpus.yaml', 'ceph_units.yaml', 'hardware_resilience.yaml', 'nut_client.yaml']),
    (['proxmox', 'pve_standalone'],
     ['repos.yaml', 'base', 'offline_cpus.yaml', 'hardware_resilience.yaml', 'nut_client.yaml']),
    (['proxmox', 'pdm'], ['repos_pdm.yaml', 'base', 'offline_cpus.yaml', 'hardware_resilience.yaml']),
    (['proxmox', 'pbs'], ['base', 'offline_cpus.yaml', 'hardware_resilience.yaml']),
])
def test_each_machine_gets_its_own_parts(groups, want):
    assert parts(groups) == want


def test_a_new_node_gets_its_repositories_before_the_upgrade():
    play = next(p for p in yaml.safe_load((ROOT / 'build_pve.yaml').read_text())
                if any('pve_node' in str(t) for t in p.get('tasks', [])))
    first = play['tasks'][0]
    assert first['ansible.builtin.include_role'] == {'name': 'pve_node', 'tasks_from': 'repos'}
    assert first['vars'] == {'pve_node_debian_release': '{{ pve_debian_release }}'}


def test_the_role_reads_only_its_own_release_variable():
    for path in [*ROLE.glob('tasks/*.yaml'), *ROLE.glob('templates/*.j2')]:
        assert 'pve_debian_release' not in path.read_text().replace('pve_node_debian_release', ''), path

"""The definitions every playbook reads, worked out from the two places things are defined by hand.

    vars/definitions/hosts.yaml            every machine, and which stacks it runs
    vars/definitions/stacks/<stack>.yaml   every stack: what it is, its containers, its databases (README.md there)

NAMES lists the variables made from them. The inventory plugin (inventory_plugins/homelab_definitions.py) gives them to
every play, so an edit of a source file counts from the next run on. See one: `python3 scripts/show_definitions.py
container_definitions mealie`. Python code and the tests read them with load().

They are plain data with the Jinja strings kept as they are. A view computed in group_vars would template every host at
once, and some entries can only be templated in the plays that define their variables (test-vm needs vm_index), so every
other play would fail. A mistake in a source stops the run while the inventory loads, before any machine is touched.

A stack's kind follows from the machine that runs it: listed under docker_stacks it is a Compose stack, under unraid_host
it belongs to the unRAID catalog, which records what unRAID's own Docker page runs.

Three lists come from the unRAID stacks (plan PR 20a): each unRAID host's unraid_containers, and
backup_exclude_containers / update_exclude_containers. unraid_host_stacks and unraid_host_user_scripts (host -> its
unraid_host block's field) are for the weekly unRAID reports (PR 20b, PR 20c). unraid_update_containers (host -> what the
update job may touch) and the stacks, containers and apps in form_lists come from the stack files too.
"""
import copy
import glob
import importlib.util
import os

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE = 'vars/definitions/hosts.yaml'
STACKS = 'vars/definitions/stacks'
STACK_FILE_KEYS = {'stack', 'containers', 'apps'}
NAMES = ('vm_definitions', 'host_definitions', 'stack_definitions', 'container_definitions', 'app_definitions',
         'unraid_stack_definitions', 'unraid_container_definitions', 'pve_definitions', 'vip_definitions',
         'docker_test_vip_offsets', 'ha_resources', 'pve_pool_exclude_vmids', 'host_ips', 'backup_exclude_containers',
         'update_exclude_containers', 'unraid_host_stacks', 'unraid_host_user_scripts', 'unraid_update_containers',
         'form_lists', 'stack_roles', 'all_definitions', 'arr_local_urls', 'dozzle_remote_agent_env')
WITH_DOMAINS = ('host_roles', 'stack_assignments')   # by full host name: only where the two domains are known


def _beside(name):
    """A module of this folder, by path: Ansible loads this file without the folder on Python's path."""
    spec = importlib.util.spec_from_file_location('homelab_' + name, os.path.join(os.path.dirname(__file__), name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dv = _beside('definitions_views')
uc = _beside('unraid_catalog')


def load_model(root=ROOT):
    with open(os.path.join(root, SOURCE)) as f:
        return (yaml.safe_load(f) or {})['host_model']


def stack_files(root, read):
    """{file name without .yaml: its content}, by name. read: path -> content."""
    return {os.path.basename(path)[:-len('.yaml')]: read(path) or {}
            for path in sorted(glob.glob(os.path.join(root, STACKS, '*.yaml')))}


def _read(path):
    with open(path) as f:
        return yaml.safe_load(f)


def join_stacks(files, hosts):
    """The five catalog variables from the stack files. files: stack_files; hosts: the host model's hosts.

    ValueError lists everything wrong with the files: a mistake here would otherwise drop a container without a word.
    """
    compose = {s for h in hosts.values() for s in (h.get('docker_stacks') or {}).get('stacks', [])}
    unraid = {s for h in hosts.values() for s in (h.get('unraid_host') or {}).get('stacks', [])}
    out = {k: {} for k in ('stack_definitions', 'container_definitions', 'app_definitions', 'unraid_stack_definitions',
                           'unraid_container_definitions')}
    problems = ['%s: in hosts.yaml, but %s/%s.yaml does not define it' % (s, STACKS, s)
                for s in sorted(compose | unraid) if 'stack' not in files.get(s, {})]
    where = {}
    for name, content in files.items():
        problems += ['%s: unknown key %s' % (name, k) for k in sorted(set(content) - STACK_FILE_KEYS)]
        is_stack, on_unraid = 'stack' in content, name in unraid
        if is_stack and (name in compose) == on_unraid:
            problems.append('%s: %s in hosts.yaml' % (name, 'both a Compose and an unRAID stack' if on_unraid
                                                      else 'no machine runs it'))
        prefix = 'unraid_' if on_unraid else ''
        if is_stack:
            out[prefix + 'stack_definitions'][name] = content['stack']
        for kind in ('containers', 'apps'):
            for key, entry in (content.get(kind) or {}).items():
                if (kind, key) in where:
                    problems.append('%s: %s is also in %s' % (name, key, where[kind, key]))
                where[kind, key] = name
                own = entry.get('stack')
                if own is not None and not (kind == 'apps' and own == 'none'):
                    problems.append('%s: %s has a stack: of its own, the file says it already' % (name, key))
                # An unRAID app has no stack to deploy or restore; `stack: none` says the same for a database only.
                keep = is_stack and (kind == 'containers' or not (on_unraid or own))
                out[prefix + 'container_definitions' if kind == 'containers' else 'app_definitions'][key] = {
                    **({'stack': name} if keep else {}), **{k: v for k, v in entry.items() if k != 'stack'}}
    if problems:
        raise ValueError('stack files:\n  ' + '\n  '.join(problems))
    return out


def load_catalog(root=ROOT):
    return join_stacks(stack_files(root, _read), load_model(root)['hosts'])


def build_views(model, catalog, *domains):
    """Every view: the machines', the stacks', and the lists that need both. `model` may still hold its profiles.

    With the two domains (the inventory plugin has them) the WITH_DOMAINS ones too.
    """
    unraid = catalog['unraid_container_definitions']
    views = dv.definitions_views(uc.with_unraid_containers(dv.resolve_profiles(model), unraid), *domains)
    views.update(catalog)
    views['backup_exclude_containers'] = uc.names_with_label(unraid, 'homelab.backup.keep_running')
    views['update_exclude_containers'] = uc.names_with_label(unraid, 'homelab.update.exclude')
    for field in ('stacks', 'user_scripts'):
        views['unraid_host_' + field] = {k: copy.deepcopy(h['unraid_host'][field]) for k, h in model['hosts'].items()
                                         if 'unraid_host' in h}
    views['unraid_update_containers'] = {k: uc.update_names(stacks, unraid)
                                         for k, stacks in views['unraid_host_stacks'].items()}
    views['form_lists'].update(dv.container_choices(model['hosts'], catalog['container_definitions'],
                                                   views['unraid_update_containers']))
    views['form_lists']['apps'] = dv.app_choices(catalog['app_definitions'], model['hosts'], {
        k: h.get('unraid_containers') for k, h in views['host_definitions'].items()})
    return views


def load(root=ROOT):
    """{name: value} for NAMES, as the plays get them."""
    views = build_views(load_model(root), load_catalog(root))
    return {name: views[name] for name in NAMES}


class FilterModule:
    """No filters: the inventory plugin, the scripts and the tests import this module. Ansible warns about a file here
    without this class."""

    def filters(self):
        return {}

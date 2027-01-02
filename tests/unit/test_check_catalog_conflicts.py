"""scripts/check_catalog_conflicts.py (plan B6, remediation #27): silent first-wins / overwrite collisions fail CI."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('check_catalog_conflicts', ROOT / 'scripts' / 'check_catalog_conflicts.py')
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

STACKS = {'s': {'globals': ['tz']}}


def test_same_key_same_value_is_fine():
    containers = {'a': {'stack': 's', 'env': {'K': 'v'}}, 'b': {'stack': 's', 'env': {'K': 'v'}}}
    assert check.env_conflicts(containers, STACKS) == []


def test_same_key_other_value_fails():
    containers = {'a': {'stack': 's', 'env': {'K': 'v'}}, 'b': {'stack': 's', 'env': {'K': 'w'}}}
    (error,) = check.env_conflicts(containers, STACKS)
    assert 'K is set by container a' in error and 'container b' in error


def test_other_stack_is_independent():
    containers = {'a': {'stack': 's', 'env': {'K': 'v'}}, 'b': {'stack': 't', 'env': {'K': 'w'}}}
    assert check.env_conflicts(containers, dict(STACKS, t={})) == []


def test_shared_image_var_needs_the_same_image():
    same = {'a': {'stack': 's', 'image': 'img', 'tag': '1'},
            'b': {'stack': 's', 'image': 'img', 'tag': '1', 'compose': {'image_var': 'A'}}}
    assert check.env_conflicts(same, STACKS) == []
    other = {'a': {'stack': 's', 'image': 'img', 'tag': '1'},
             'b': {'stack': 's', 'image': 'img', 'tag': '2', 'compose': {'image_var': 'A'}}}
    assert [e for e in check.env_conflicts(other, STACKS) if 'A_TAG' in e]
    borrow = {'a': {'stack': 's', 'image': 'img', 'tag': '1'}, 'b': {'stack': 's', 'compose': {'image_var': 'A'}}}
    assert check.env_conflicts(borrow, STACKS) == []


def test_global_shadowing_fails():
    containers = {'a': {'stack': 's', 'env': {'TZ': 'UTC', 'PUID': '1'}}}
    (error,) = check.env_conflicts(containers, STACKS)   # PUID is not one of this stack's globals
    assert 'TZ' in error


def test_env_extra_branches_are_not_conflicts_but_member_keys_are():
    extra = 'X=\n{% if a -%}\nX=1\n{% else -%}\nX=2\n{% endif -%}\nK=z'
    stacks = {'s': {'globals': [], 'env_extra': extra}}
    (error,) = check.env_conflicts({'a': {'stack': 's', 'env': {'K': 'v'}}}, stacks)
    assert 'env_extra sets K' in error


def _entry(kind, key, subdomain, aliases=()):
    return {'kind': kind, 'key': key, 'swag': {'subdomain': subdomain, 'aliases': list(aliases)}}


def test_duplicate_subdomain_and_alias_fail():
    assert check.proxy_conflicts([_entry('label', 'a', 'a'), _entry('label', 'b', 'b', ['c'])]) == []
    assert len(check.proxy_conflicts([_entry('label', 'x', 'x'), _entry('proxy_key', 'x', 'x')])) == 1
    assert len(check.proxy_conflicts([_entry('label', 'a', 'a', ['b']), _entry('vm_def', 'b', 'b')])) == 1


def test_cleanuparr_style_double_entry_is_caught_by_the_real_catalog():
    # Labels with a subdomain plus a proxy: block, without homelab.proxy.complex, render two site-confs (#21).
    module = check._filter_module('service_catalog')
    definition = {'stack': 'media', 'compose': {'labels': {'homelab.proxy.subdomain': 'app'}}, 'proxy': {'subdomain': 'app'}}
    catalog = module.service_catalog({'app': definition}, {}, {}, '')
    assert check.proxy_conflicts(catalog)
    definition['compose']['labels']['homelab.proxy.complex'] = 'true'
    assert check.proxy_conflicts(module.service_catalog({'app': definition}, {}, {}, '')) == []


def test_a_proxied_service_needs_a_tile_in_a_known_group():
    layout = [{'tab': 't', 'groups': [{'name': 'Web'}]}]

    def problems(**dashboard):
        site = {'stack': 's', 'image': 'i', 'compose': {'labels': {
            'homelab.proxy.subdomain': 'site', 'homelab.proxy.port': '80'}}, **dashboard}
        return check.dashboard_errors({'site': site}, {'apps': {'stacks': ['s']}}, {}, layout)

    assert problems(dashboard={'group': 'Web'}) == problems(dashboard={'hide': True}) == []
    (missing,) = problems()
    (unknown,) = problems(dashboard={'group': 'Wbe'})
    assert 'site (site.*)' in missing and "unknown group 'Wbe'" in unknown


def test_repo_has_no_conflicts(capsys):
    assert check.main() == 0, capsys.readouterr().out

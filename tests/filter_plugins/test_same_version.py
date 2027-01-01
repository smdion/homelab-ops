"""filter_plugins/same_version.py: two containers that only work together on the same version."""
import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('same_version', ROOT / 'filter_plugins' / 'same_version.py')
sv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sv)


def _pair(**follower):
    return {'the_server': {'stack': 's', 'tag': '1.0'},
            'the_api': {'stack': 's', 'tag': '1.0', 'same_version_as': 'the_server', **follower}}


def test_the_same_version_is_fine_and_gives_the_live_names():
    assert sv.same_version_problems(_pair()) == []
    assert sv.same_version_pairs(_pair(compose={'container_name': 'api'})) == ['api=the-server']


@pytest.mark.parametrize('change,says', [
    ({'tag': '1.1'}, 'the_api is on 1.1 and the_server on 1.0'),
    ({'stack': 't'}, 'another stack'),
    ({'same_version_as': 'gone'}, "'gone', which is not another container"),
    ({'same_version_as': 'the_api'}, 'not another container'),
])
def test_what_ci_refuses(change, says):
    (problem,) = sv.same_version_problems(_pair(**change))
    assert says in problem


def test_actual_and_its_api_are_a_pair():
    path = ROOT / 'vars/definitions/generated/container_definitions.yaml'
    containers = yaml.safe_load(path.read_text())['container_definitions']
    assert 'actual-http-api=actual-budget' in sv.same_version_pairs(containers)

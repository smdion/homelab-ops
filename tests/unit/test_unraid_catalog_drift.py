"""The weekly unRAID catalog report (plan PR 20b): files/unraid/unraid_containers.py never prints a setting's value, and
unraid_catalog_drift reports each kind of difference and nothing else."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import unraid_catalog as uc  # noqa: E402

spec = importlib.util.spec_from_file_location('unraid_containers', ROOT / 'files/unraid/unraid_containers.py')
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)

STACKS = {'s': {'network': 'br0'}, 'other': {'network': False}}
CATALOG = {
    'my_app': {'image': 'x/app', 'tag': 'latest', 'stack': 's', 'env': {'APP_TOKEN': 'hunter2'}, 'compose': {
        'base': 'baseuid', 'network_mode': 'bridge', 'ports': ['80:8080', '53:53/udp'], 'devices': ['/dev/dri:/dev/dri'],
        'environment': {'TOKEN': '${APP_TOKEN}'}, 'volumes': ['${APPSDIR}/app:/config', '/mnt/user/m:/m:ro,slave'],
        'command': ['agent']}},
    'fixed': {'image': 'x/fixed', 'tag': '1', 'stack': 's', 'compose': {'base': 'baseenv', 'static_ip': '192.0.2.9'}},
    'elsewhere': {'image': 'x/e', 'tag': '1', 'stack': 'other', 'compose': {'network_mode': 'bridge'}},
}
IMAGE = {'Env': ['PATH=/bin', 'HOME=/root'], 'Cmd': ['serve']}


def _inspect(name, image, env, **over):
    host = {'NetworkMode': 'bridge', 'PortBindings': None, 'Binds': None, 'Devices': None, 'Privileged': False}
    host.update(over.pop('host', {}))
    return {'Name': '/' + name, 'HostConfig': host,
            'Config': {'Image': image, 'Env': env, 'Cmd': over.get('cmd', ['serve'])},
            'NetworkSettings': {'Networks': over.get('nets', {})}}


@pytest.fixture
def live():
    app = _inspect('my-app', 'x/app', ['PATH=/bin', 'HOME=/root', 'TZ=UTC', 'PUID=99', 'PGID=100', 'UMASK=022',
                                       'TOKEN=hunter2', 'HOST_OS=Unraid', 'TCP_PORT_80=80'], cmd=['agent'],
                   host={'PortBindings': {'8080/tcp': [{'HostPort': '80'}], '53/udp': [{'HostPort': '53'}]},
                         'Binds': ['/mnt/user/appdata/app/:/config:rw', '/mnt/user/m/:/m:slave,ro'],
                         'Devices': [{'PathOnHost': '/dev/dri'}]})
    fixed = _inspect('fixed', 'x/fixed:1', ['PATH=/bin', 'TZ=UTC'], host={'NetworkMode': 'br0'},
                     nets={'br0': {'IPAMConfig': {'IPv4Address': '192.0.2.9'}}})
    return [script.describe(c, IMAGE) for c in (app, fixed)]


def _drift(live):
    return uc.unraid_catalog_drift(live, ['s'], CATALOG, STACKS)


def test_no_value_leaves_the_host(live):
    text = json.dumps(live)
    assert 'TOKEN' in text
    assert 'hunter2' not in text and '"agent"' not in text


def test_a_matching_host_has_no_drift(live):
    assert _drift(live) == []


@pytest.mark.parametrize('field, value, line', [
    ('image', 'x/app:2', 'my-app: image is x/app:2, catalog has x/app:latest'),
    ('network', 'host', 'my-app: network is host, catalog has bridge'),
    ('address', '192.0.2.1', 'my-app: address is 192.0.2.1, catalog has none'),
    ('privileged', True, 'my-app: privileged is True, catalog has none'),
    ('ports', ['80:8080/tcp'], 'my-app: port 53:53/udp is missing on the host'),
    ('devices', ['/dev/dri', '/dev/sda'], 'my-app: device /dev/sda is not in the catalog'),
    ('command_sha256', None, 'my-app: the start command differs'),
])
def test_each_difference_is_one_line(live, field, value, line):
    live[0][field] = value
    assert _drift(live) == [line]


def test_folder_and_setting_differences(live):
    live[0]['binds'] = ['/mnt/user/appdata/app:/config', '/mnt/user/m:/m:ro']
    live[0]['env'] = [e for e in live[0]['env'] if e != 'PUID'] + ['NEW']
    assert _drift(live) == [
        'my-app: folder /mnt/user/m:/m:ro,slave is missing on the host',
        'my-app: folder /mnt/user/m:/m:ro is not in the catalog',
        'my-app: setting PUID is missing on the host', 'my-app: setting NEW is not in the catalog']


def test_a_changed_value_is_named_and_not_shown(live):
    live[0]['env_values'] = script.env_values(['TOKEN=other'])
    assert _drift(live) == ['my-app: setting TOKEN has another value than the catalog']


@pytest.mark.parametrize('text, value', [
    ('"true"', 'true'), ('""', ''), ('3306', '3306'), ('022', '022'), ('/', '/'), ('${A}', "it's {x} #1"),
    ('x-${A}', "x-it's {x} #1"), ('%(t)s', None)])
def test_a_value_is_compared_as_compose_would_pass_it(text, value):
    entry = {'env': {'A': "it's {x} #1"}, 'compose': {'environment': {'N': text}}}
    if value is None:   # not valid YAML without quotes: scripts/check_container_catalog.py reports it in CI
        with pytest.raises(uc.yaml.YAMLError):
            uc._env_values(entry)
        return
    assert uc._env_values(entry) == {'N': value}
    assert script.env_values(['N=' + value]) == {'N': uc.fingerprint('N', value)}


def test_a_setting_made_from_a_stack_global_is_not_compared():
    assert uc._env_values({'compose': {'environment': {'N': '${TZ}'}}}) == {}


def test_added_and_removed_containers(live):
    live[1]['name'] = 'new'
    assert _drift(live) == ['fixed: in the catalog, not on the host', 'new: on the host, not in the catalog']


def test_a_host_that_reports_nothing_is_an_error():
    with pytest.raises(ValueError):
        _drift([])


def test_report_names_the_host(live):
    live[0]['network'] = 'host'
    results = [{'item': {'key': 'nas', 'value': ['s']}, 'stdout': json.dumps(live)}]
    assert uc.unraid_catalog_report(results, CATALOG, STACKS) == [
        'nas my-app: network is host, catalog has bridge']

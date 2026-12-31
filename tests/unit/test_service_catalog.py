"""filter_plugins/service_catalog.py (remediation #26, #28).

The compose port parser is shared with scripts/validate_port_conflicts.py: an `ip:host:container` mapping used to
yield the bind address as the "port" in _first_port (and in the conflict checker). The catalog and dashboard
filters are also checked on small definitions and on the repo's real ones.
"""
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import service_catalog as sc  # noqa: E402


@pytest.mark.parametrize('mapping,expected', [
    ('8080:80', ('8080', '80', 'tcp')),
    ('8080:80/udp', ('8080', '80', 'udp')),
    ('8080:80/TCP', ('8080', '80', 'tcp')),
    ('127.0.0.1:8080:80', ('8080', '80', 'tcp')),
    ('0.0.0.0:53:53/udp', ('53', '53', 'udp')),
    ('[::1]:8080:80', ('8080', '80', 'tcp')),
    ('127.0.0.1::80', ('', '80', 'tcp')),
    ('80', (None, '80', 'tcp')),
    ('80/udp', (None, '80', 'udp')),
    (8080, (None, '8080', 'tcp')),
    ('8000-8010:8000-8010', ('8000-8010', '8000-8010', 'tcp')),
])
def test_split_port_mapping(mapping, expected):
    assert sc.split_port_mapping(mapping) == expected


def test_steam_icons_from_the_lookups():
    def lookup(appid, data):
        return {'item': appid, 'json': {'data': data}}

    base = 'https://cdn.cloudflare.steamstatic.com/steamcommunity/public/images/apps/'
    assert sc.homepage_steam_icons([lookup('892970', {'892970': {'common': {'icon': 'abc'}}}),
                                    lookup('1', {'1': {'common': {}}}), lookup('2', {}),
                                    {'item': '3', 'failed': True}]) == {'892970': base + '892970/abc.jpg'}
    assert sc.homepage_steam_icons([]) == {}


def _def(*ports):
    return {'compose': {'ports': list(ports)}}


@pytest.mark.parametrize('ports,expected', [
    ((), ''),
    (('8080:80',), '8080'),
    (('127.0.0.1:8080:80', '9000:9000'), '8080'),   # was '127.0.0.1'
    (('80',), '80'),
])
def test_first_port(ports, expected):
    assert sc._first_port(_def(*ports)) == expected


@pytest.mark.parametrize('ports,port,published,container', [
    (('8080:80',), '80', '8080', '80'),
    (('127.0.0.1:8080:80',), '80', '8080', '80'),
    (('8080:80/udp',), 80, '8080', '80'),
    (('9000:9000',), '9000', '9000', '9000'),
    ((), '80', '80', '80'),                        # no mapping: the port is returned unchanged
])
def test_published_and_container_port(ports, port, published, container):
    d = _def(*ports)
    assert sc._published_port(d, port) == published
    assert sc._container_port(d, published) == container


VMS = {
    'core': {'vm_ip': '192.0.2.10', 'stacks': ['core']},
    'apps': {'vm_ip': '192.0.2.20', 'stacks': ['apps']},
}
HOSTS = {'nas': {'proxy': [{'subdomain': 'nas', 'upstream_ip': '192.0.2.30', 'port': 5000}]}}


def _label(sub, **extra):
    labels = {'homelab.proxy.subdomain': sub}
    labels.update({'homelab.proxy.' + k: v for k, v in extra.items()})
    return labels


CONTAINERS = {
    'web': {'stack': 'apps', 'compose': {'ports': ['127.0.0.1:8080:80'], 'labels': _label('web')}},
    'auth': {'stack': 'core', 'compose': {'ports': ['9000:9000'],
                                          'labels': _label('auth', auth='false', websocket='true')}},
    'complex': {'stack': 'apps', 'compose': {'ports': ['7000:70']},
                'proxy': {'subdomain': 'cx', 'locations': [{'path': '/'}, {'path': '/api', 'port': 7001}]}},
    'skipped': {'stack': 'apps', 'compose': {'ports': ['6000:60'], 'labels': _label('sk', complex='true')}},
}


def test_service_catalog_kinds_and_order():
    cat = sc.service_catalog(CONTAINERS, VMS, HOSTS, swag_role='core')
    assert [(e['kind'], e['key']) for e in cat] == [
        ('label', 'web'), ('label', 'auth'), ('proxy_key', 'complex'), ('host_def', 'nas_0')]


def test_swag_proxies_upstreams_and_ports():
    by_name = {p['name']: p for p in sc.swag_proxies(CONTAINERS, VMS, HOSTS, swag_role='core')}
    # Another VM: its IP and the published host port (not the bind address).
    assert (by_name['web']['upstream_ip'], by_name['web']['port']) == ('192.0.2.20', '8080')
    # SWAG's own VM: the docker name, to avoid hairpin NAT.
    assert by_name['auth']['upstream_ip'] == 'auth'
    assert (by_name['auth']['auth'], by_name['auth']['websocket']) == (False, True)
    # A location without a port inherits the entry's port; an explicit one is kept.
    assert [loc['port'] for loc in by_name['complex']['locations']] == ['7000', 7001]
    assert by_name['nas_0']['upstream_ip'] == '192.0.2.30'
    assert 'skipped' not in by_name


def test_dashboard_tiles_address_and_hide():
    containers = {
        'app': {'stack': 'apps', 'compose': {'ports': ['8080:80'], 'labels': _label('app')},
                'dashboard': {'group': 'G', 'widget': {'type': 't'}}},
        'local': {'stack': 'core', 'compose': {'ports': ['8181:81'], 'labels': _label('local')},
                  'dashboard': {'group': 'G', 'widget': {'type': 't'}}},
        'hidden': {'stack': 'apps', 'compose': {'ports': ['1:1'], 'labels': _label('hidden')},
                   'dashboard': {'hide': True}},
    }
    tiles = {t['key']: t for t in sc.dashboard_tiles(containers, VMS, domain='example.test', swag_role='core',
                                                     local_role='core')}
    assert set(tiles) == {'app', 'local'}
    assert tiles['app']['widget']['url'] == 'http://192.0.2.20:8080'
    # Same host as Homepage: container name and container-side port (no hairpin).
    assert tiles['local']['widget']['url'] == 'http://local:81'
    assert tiles['app']['href'] == 'https://app.example.test'


def _real():
    out = {}
    for rel in ('vm_definitions', 'host_definitions', 'container_definitions'):
        out.update(yaml.safe_load((ROOT / 'vars' / 'definitions' / 'generated' / f'{rel}.yaml').read_text()) or {})
    return out


def test_real_definitions():
    """Every proxied container on the real definitions gets a numeric port, never a bind address."""
    v = _real()
    proxies = sc.swag_proxies(v['container_definitions'], v['vm_definitions'], v['host_definitions'], 'core')
    assert proxies
    for p in proxies:
        if p['source'] in ('label', 'proxy_key') and p['port'] != '':
            assert '.' not in str(p['port']) and ':' not in str(p['port']), p

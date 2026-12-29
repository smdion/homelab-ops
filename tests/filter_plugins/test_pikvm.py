"""filter_plugins/pikvm.py: PiKVM's override.yaml from the definitions."""
import copy
from pathlib import Path

import pikvm
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DEFS = yaml.safe_load((ROOT / 'vars/definitions/pikvm_definitions.yaml').read_text())['pikvm_definitions']
DERIVED = yaml.safe_load((ROOT / 'vars/definitions/derived_definitions.yaml').read_text())


def build(defs=DEFS):
    return pikvm.pikvm_override(defs, DERIVED['pve_definitions'], '/opt/cmd')


def test_every_button_on_the_page_exists_and_every_driver_is_defined():
    gpio = build()['kvmd']['gpio']
    shown = [cell.split('|')[0] for row in gpio['view']['table'] for cell in row if not cell.startswith('#')]
    assert shown and set(shown) <= set(gpio['scheme'])
    assert {c['driver'] for c in gpio['scheme'].values() if 'driver' in c} == set(gpio['drivers'])


def test_a_source_on_the_first_switch_is_one_press():
    gpio = build()['kvmd']['gpio']
    assert gpio['scheme']['homeone_button'] == {'driver': 'ez', 'pin': 1, 'mode': 'output', 'switch': False}


def test_a_source_on_the_second_switch_goes_through_the_link():
    gpio = build()['kvmd']['gpio']
    assert gpio['scheme']['sentinel_button']['driver'] == 'select_sentinel'
    assert gpio['drivers']['select_sentinel']['cmd'] == ['/bin/bash', '/opt/cmd/select_source', 'ch3_button', 'ch6_button']


def test_power_buttons():
    drivers = build()['kvmd']['gpio']['drivers']
    assert drivers['wol_homeone']['mac'] == DERIVED['pve_definitions']['homeone']['wol_mac']
    assert drivers['off_viscount']['cmd'][2:] == ['off', 'switch.rack_pdu_viscount1', 'switch.rack_pdu_viscount2']
    # YAML reads a bare on / off as true / false, and PiKVM would then run "outlet True"
    assert yaml.safe_load(yaml.safe_dump(drivers))['on_liberty']['cmd'][2] == 'on'


def test_the_vnc_server_offers_no_encrypted_login():
    assert build()['vnc']['auth'] == {'vencrypt': {'enabled': False}}
    assert set(DEFS['vnc']['allowed_hosts']) <= set(DERIVED['host_ips'])


def test_every_guacamole_entry_opens_the_source_it_names():
    ports = dict(item.split('=') for item in pikvm.pikvm_relay_sources(DEFS).split())
    entries = pikvm.pikvm_guac_connections(DEFS)
    assert [e['name'] for e in entries][:2] == ['PiKVM - Current source', 'PiKVM - Defiance']
    assert len(entries) == len(ports) == len(DEFS['sources']) + 1
    names = {s['name']: s['key'] + '_button' for s in DEFS['sources']}
    for entry in entries[1:]:
        button = ports[entry['port']]
        assert button == names[entry['name'].split(' - ')[1]]
        assert button in build()['kvmd']['gpio']['scheme']
    assert ports[entries[0]['port']] == ''


def test_the_guacamole_sync_writes_the_picture_settings():
    import guacamole
    entry = pikvm.pikvm_guac_connections(DEFS)[1]
    sql = guacamole.guac_connections_sql([entry], {'Appliances': 13}, {})
    for text in ("'encodings', 'tight'", "'quality-level', '8'", "'hostname', 'pikvm-relay'", "'port', '5901'"):
        assert text in sql


@pytest.mark.parametrize('change, text', [
    ({'input': 3}, 'is taken'), ({'input': 1}, 'is taken'), ({'input': 4}, 'no input'), ({'key': 'a-b'}, 'unique')])
def test_a_wrong_source_is_refused(change, text):
    defs = copy.deepcopy(DEFS)
    defs['sources'][0].update(change)
    with pytest.raises(ValueError, match=text):
        build(defs)

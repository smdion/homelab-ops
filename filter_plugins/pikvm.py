"""PiKVM: /etc/kvmd/override.yaml from vars/definitions/pikvm_definitions.yaml.

Pure Python with no Ansible imports.

Usage (Ansible):
    {{ pikvm_definitions | pikvm_override(pve_definitions, '/opt/cmd') }}
      The whole override as a dict: the ezcoo switches, a button per source, the power buttons, the VNC server.
      pve_definitions gives the WoL address of the Proxmox nodes; the last argument is the folder of the scripts.

Names in PiKVM: ch<N>_led / ch<N>_button are the raw inputs (switch a = 0-3, switch b = 4-7), <key>_button selects a source
whatever switch it is on. A source's button is what an outside caller presses:
    POST /api/gpio/pulse?channel=<key>_button&wait=true
"""

import re

INPUTS = 4      # per ezcoo switch


def _pulse(driver, pin=0):
    return {'driver': driver, 'pin': pin, 'mode': 'output', 'switch': False}


def _check(defs):
    seen = set()
    for s in defs['sources']:
        place = (s['switch'], s['input'])
        if s['switch'] not in defs['switches'] or not 0 <= s['input'] < INPUTS:
            raise ValueError('PiKVM source %s: no input %s on switch %s' % (s['key'], s['input'], s['switch']))
        if place in seen or place == (defs['link']['switch'], defs['link']['input']):
            raise ValueError('PiKVM source %s: input %s of switch %s is taken' % (s['key'], s['input'], s['switch']))
        seen.add(place)
    for group in ('sources', 'power'):
        keys = [e['key'] for e in defs[group]]
        bad = [k for k in keys if not re.match(r'^[a-z][a-z0-9_]*$', k)]
        if bad or len(set(keys)) != len(keys):
            raise ValueError('PiKVM %s: every key must be unique, in a-z, 0-9 and _: %s' % (group, keys))


def pikvm_override(defs, pve_definitions, script_dir):
    _check(defs)
    names = list(defs['switches'])
    link = defs['link']

    def channel(switch, pin):
        return 'ch%d' % (names.index(switch) * INPUTS + pin)

    def script(name, *args):
        return {'type': 'cmd', 'cmd': ['/bin/bash', '%s/%s' % (script_dir, name)] + list(args)}

    drivers, scheme, table = {}, {'pikvm_led': {'pin': 0, 'mode': 'input'}}, [[], ['#Source'], []]
    for name, switch in defs['switches'].items():
        drivers[switch['driver']] = {'type': 'ezcoo', 'protocol': 2, 'device': switch['device']}
        for pin in range(INPUTS):
            scheme[channel(name, pin) + '_led'] = {'driver': switch['driver'], 'pin': pin, 'mode': 'input'}
            scheme[channel(name, pin) + '_button'] = _pulse(switch['driver'], pin)

    for s in defs['sources']:
        button, raw = s['key'] + '_button', channel(s['switch'], s['input'])
        if s['switch'] == link['switch']:
            scheme[button] = _pulse(defs['switches'][s['switch']]['driver'], s['input'])
        else:
            drivers['select_' + s['key']] = script('select_source', channel(link['switch'], link['input']) + '_button',
                                                   raw + '_button')
            scheme[button] = _pulse('select_' + s['key'])
        led = raw + '_led' + ('' if s['switch'] == link['switch'] else '|blue')
        table.append(['#%s: %s' % (s['switch'].upper(), s['name']), led, button + '|Control'])

    table += [[], ['#Power'], []]
    for p in defs['power']:
        mac = p.get('wol_mac') or (pve_definitions.get(p['key']) or {}).get('wol_mac')
        if not mac:
            raise ValueError('PiKVM power %s: no wol_mac here and none in its pve_node block' % p['key'])
        drivers['wol_' + p['key']] = {'type': 'wol', 'mac': mac}
        for state in ('off', 'on'):
            drivers['%s_%s' % (state, p['key'])] = script('outlet', state, *p['outlets'])
        for kind in ('wol', 'off', 'on'):
            scheme['%s_%s' % (kind, p['key'])] = _pulse('%s_%s' % (kind, p['key']))
        table.append(['#' + p['name'], 'wol_%s|WoL' % p['key'], 'off_%s|confirm|Off' % p['key'], 'on_%s|On' % p['key']])

    drivers['reboot'] = {'type': 'cmd', 'cmd': ['/usr/bin/sudo', 'reboot']}
    drivers['restart_service'] = {'type': 'cmd', 'cmd': ['/usr/bin/sudo', 'systemctl', 'restart', 'kvmd']}
    scheme['reboot_button'] = _pulse('reboot')
    scheme['restart_service_button'] = _pulse('restart_service')
    table += [[], ['#System'], [],
              ['#PiKVM', 'pikvm_led|white', 'restart_service_button|confirm|Service', 'reboot_button|confirm|Reboot']]

    return {
        'kvmd': {'auth': {'enabled': False},
                 'gpio': {'drivers': drivers, 'scheme': scheme,
                          'view': {'table': table, 'header': {'title': 'Source Control'}}}},
        # Guacamole's VNC library picks an encrypted login it cannot finish when PiKVM offers one.
        'vnc': {'server': {'port': defs['vnc']['port']}, 'auth': {'vencrypt': {'enabled': False}}},
    }


class FilterModule(object):
    def filters(self):
        return {
            'pikvm_override': pikvm_override,
        }

#!/usr/bin/env python3
"""amp_feed — AMP game-server status for Homepage's Games tiles.

Runs in the amp-feed container (homepage stack). Every INTERVAL seconds it asks the AMP panel (ADSModule/GetInstances, one
call for all instances), plus each running instance for who is online (Core/GetUserList, through the panel's proxy),
and writes OUT atomically; attention-feed serves that directory, so Homepage reads
http://attention-feed/amp.json. The Games tiles are generated from AMP's instance registry
(filter_plugins/service_catalog.py amp_game_tiles) and map instances.<InstanceName>.* from this file.

Account: a local AMP user whose role grants only Core.Special (needed to log in at all) and Instances.* (see every
instance) — no in-instance permissions, so it can't start, stop or change anything (verified 2026-11-30). AMP's API
only takes AMP's own logins, not OIDC tokens, so this can't be an Authentik service account.

Env: AMP_URL (e.g. http://10.0.0.70:8080), AMP_USERNAME, AMP_PASSWORD, INTERVAL (default 60), OUT (default
/data/amp.json). Standard library only (runs on the stock python image).
"""
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

AMP_URL = os.environ['AMP_URL'].rstrip('/')
USER, PASSWORD = os.environ['AMP_USERNAME'], os.environ['AMP_PASSWORD']
INTERVAL = int(os.environ.get('INTERVAL', '60'))
OUT = os.environ.get('OUT', '/data/amp.json')

# AMP ApplicationState values (instance running, app state); -1 = the instance itself isn't running.
STATES = {0: 'Stopped', 5: 'Starting', 7: 'Configuring', 10: 'Starting', 20: 'Running', 30: 'Restarting',
          40: 'Stopping', 45: 'Sleeping', 50: 'Sleeping', 60: 'Waiting', 70: 'Installing', 75: 'Updating',
          80: 'Updating', 100: 'Failed', 200: 'Suspended', 250: 'Maintenance', 999: 'Unknown'}


def call(endpoint, body):
    req = urllib.request.Request(f'{AMP_URL}/API/{endpoint}', json.dumps(body).encode(),
                                 {'Content-Type': 'application/json', 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def login():
    resp = call('Core/Login', {'username': USER, 'password': PASSWORD, 'token': '', 'rememberMe': False})
    if not resp.get('success'):
        raise RuntimeError('AMP login refused (check the account and its role)')
    return resp['sessionID']


def gib(mb):
    return f'{mb / 1024:.1f}'


def snapshot(session):
    """{InstanceName: {...}} from GetInstances; None when the session is no longer valid."""
    res = call('ADSModule/GetInstances', {'SESSIONID': session})
    if not isinstance(res, list):          # an error object (expired session, missing permission)
        return None
    out = {}
    for target in res:
        for i in target.get('AvailableInstances', []):
            if i.get('Module') == 'ADS':
                continue
            m = i.get('Metrics') or {}
            users, cpu, mem = m.get('Active Users') or {}, m.get('CPU Usage') or {}, m.get('Memory Usage') or {}
            running = bool(i.get('Running'))
            status = STATES.get(i.get('AppState'), f"State {i.get('AppState')}") if running else 'Offline'
            out[i['InstanceName']] = {
                'name': i.get('FriendlyName'),
                # The game, same source as the tile icons (service_catalog amp_game_tiles)
                'game': (i.get('DeploymentArgs') or {}).get('GenericModule.App.DisplayName')
                        or i.get('ModuleDisplayName') or '',
                'status': status,
                'online': running and i.get('AppState') == 20,
                'players': f"{users.get('RawValue', 0)} / {users.get('MaxValue', 0)}" if running else '–',
                'cpu': f"{cpu.get('Percent', 0)}%" if running else '–',
                'memory': f"{gib(mem.get('RawValue', 0))} / {gib(mem.get('MaxValue', 0))} GB" if running else '–',
                'players_online': int(users.get('RawValue', 0) or 0) if running else 0,
                'memory_mb': int(mem.get('RawValue', 0) or 0) if running else 0,
                'who_list': who_online(i['InstanceID']) if running else [],
            }
            out[i['InstanceName']]['who'] = ', '.join(out[i['InstanceName']]['who_list']) or '–'
    return out


# Per-instance sessions for Core/GetUserList (who is online). The monitor account may call it on any instance it can
# open (Instances.*), no in-instance permission needed (verified 2026-12-01). Logged in once, reused until it fails.
_instance_sessions = {}


def _instance_call(instance_id, endpoint, body):
    req = urllib.request.Request(f'{AMP_URL}/API/ADSModule/Servers/{instance_id}/API/{endpoint}',
                                 json.dumps(body).encode(),
                                 {'Content-Type': 'application/json', 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def who_online(instance_id):
    """Sorted names of the players online on a running instance; ['?'] when it can't be read."""
    for _attempt in (1, 2):
        sid = _instance_sessions.get(instance_id)
        try:
            if sid is None:
                login_resp = _instance_call(instance_id, 'Core/Login', {'username': USER, 'password': PASSWORD,
                                                                        'token': '', 'rememberMe': False})
                if not login_resp.get('success'):
                    return ['?']
                sid = _instance_sessions[instance_id] = login_resp['sessionID']
            users = _instance_call(instance_id, 'Core/GetUserList', {'SESSIONID': sid})
            if isinstance(users, dict) and not users.get('Title'):
                return sorted(users.values(), key=str.lower)
        except (urllib.error.URLError, OSError, ValueError, KeyError):
            pass
        _instance_sessions.pop(instance_id, None)    # expired or failed: log in again once
    return ['?']


def uptime(session):
    """The AMP panel's uptime ("D:HH:MM:SS" from Core/GetStatus) as "2d 13h", or '–'."""
    try:
        raw = call('Core/GetStatus', {'SESSIONID': session}).get('Uptime') or ''
        d, h, m, _ = (int(x) for x in raw.split(':'))
        return f'{d}d {h}h' if d else f'{h}h {m}m'
    except (ValueError, TypeError, AttributeError, urllib.error.URLError, OSError):
        return '–'


def summary(instances, panel_uptime):
    """The AMP card: instances running / total, players online, RAM used by game servers, panel uptime."""
    running = [i for i in instances.values() if i['status'] != 'Offline']
    names = sorted({n for i in instances.values() for n in i.get('who_list', []) if n != '?'}, key=str.lower)
    # The Online card (Homepage dynamic-list): one row per player with their server; a placeholder row when empty.
    # `where` = server, newline, game (dropped when the server is named after it); the card's custom.css shows the
    # second line as smaller subtext (homepage_custom_css).
    playing = sorted(({'player': n, 'server': i['name'], 'game': i.get('game', ''),
                       'where': i['name'] if i.get('game', '') in ('', i['name']) else f"{i['name']}\n{i['game']}"}
                      for i in instances.values() for n in i.get('who_list', []) if n != '?'),
                     key=lambda r: (r['player'].lower(), r['server']))
    return {'running': f'{len(running)} / {len(instances)}',
            'online_list': playing or [{'player': 'Nobody online', 'server': '', 'game': '', 'where': ''}],
            'players': str(sum(i['players_online'] for i in instances.values())),
            'who': ', '.join(names) or '–',
            'memory': f"{gib(sum(i['memory_mb'] for i in instances.values()))} GB",
            'uptime': panel_uptime}


def write(instances, error='', panel_uptime='–'):
    doc = {'generated': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
           'error': error, 'summary': summary(instances, panel_uptime), 'instances': instances}
    tmp = OUT + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(doc, f, indent=1)
    os.replace(tmp, OUT)


def main():
    session, last = None, {}
    while True:
        try:
            if session is None:
                session = login()
            data = snapshot(session)
            if data is None:                       # session expired: log in again once, right away
                session = login()
                data = snapshot(session) or {}
            last = data
            write(data, panel_uptime=uptime(session))
        except (urllib.error.URLError, OSError, RuntimeError, ValueError, KeyError) as e:
            session = None
            print(f'amp_feed: {type(e).__name__}: {e}', file=sys.stderr, flush=True)
            write(last, error=str(e)[:200])        # keep the last good data, flag the error
        time.sleep(INTERVAL)


if __name__ == '__main__':
    main()

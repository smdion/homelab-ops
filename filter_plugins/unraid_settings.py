"""unRAID settings and User Scripts drift (plan PR 20c): what the hosts have against vars/configs/records/unraid_settings.yaml
and each host's unraid_host.user_scripts (vars/definitions/hosts.yaml).

Used by tasks/monitoring/unraid_settings_check.yaml; unit-tested in tests/unit/test_unraid_settings.py.

    {{ unraid_settings | unraid_settings_for('redemption') }}   the host's wanted settings (all + its own)
    {{ wanted | unraid_settings_request }}                      the argument of files/unraid/unraid_settings.py
    {{ results | unraid_settings_report(unraid_settings, unraid_host_user_scripts, script_hashes) }}
                                                                ['<host> <what differs>', ...]
"""

import copy
import json


def unraid_settings_for(settings, host):
    out = copy.deepcopy(settings['all'])
    for key, value in ((settings.get('hosts') or {}).get(host) or {}).items():
        if key == 'files':
            for path, wanted in value.items():
                out['files'].setdefault(path, {}).update(wanted)
        elif isinstance(value, dict):
            out[key].update(value)
        else:
            out[key] = value
    return out


def unraid_settings_request(wanted):
    return {'files': {path: sorted(keys) for path, keys in wanted['files'].items()}, 'scrutiny': sorted(wanted['scrutiny'])}


def _settings_drift(live, wanted):
    groups = [(path.rsplit('/', 1)[-1], keys, live['files'][path]) for path, keys in wanted['files'].items()]
    groups.append(('Scrutiny', wanted['scrutiny'], live['scrutiny']))
    out = []
    for label, want, have in groups:
        for key in sorted(want):
            if have[key] is None:
                out.append('%s: %s is not set, want %s' % (label, key, want[key]))
            elif str(have[key]) != str(want[key]):
                out.append('%s: %s is %s, want %s' % (label, key, have[key], want[key]))
    agents = set(wanted['notification_agents'])
    out += ['notification agent %s is not enabled' % a for a in sorted(agents - set(live['agents']))]
    out += ['notification agent %s is not in the definitions' % a for a in sorted(set(live['agents']) - agents)]
    return out


def _script_drift(live, wanted, hashes):
    out = ['user script %s: missing on the host' % n for n in sorted(set(wanted) - set(live))]
    out += ['user script %s: not in hosts.yaml' % n for n in sorted(set(live) - set(wanted))]
    for name in sorted(set(wanted) & set(live)):
        want, have = wanted[name], live[name]
        if have['frequency'] != want['frequency']:
            out.append('user script %s: schedule is %s, want %s' % (name, have['frequency'], want['frequency']))
        elif have['cron'] != want.get('cron'):
            out.append('user script %s: cron is %s, want %s' % (name, have['cron'] or 'none', want.get('cron') or 'none'))
        if 'src' in want and have['sha256'] != hashes[want['src']]:
            out.append('user script %s: content differs from %s' % (name, want['src']))
    return out


def unraid_settings_report(results, settings, user_scripts, hashes):
    """results: loop results of files/unraid/unraid_settings.py with item = the host. hashes: {src: sha256 as deployed}."""
    out = []
    for result in results:
        host, live = result['item'], json.loads(result['stdout'])
        lines = _settings_drift(live, unraid_settings_for(settings, host))
        out += ['%s %s' % (host, line) for line in lines + _script_drift(live['user_scripts'], user_scripts[host], hashes)]
    return out


class FilterModule:
    def filters(self):
        return {
            'unraid_settings_for': unraid_settings_for,
            'unraid_settings_request': unraid_settings_request,
            'unraid_settings_report': unraid_settings_report,
        }

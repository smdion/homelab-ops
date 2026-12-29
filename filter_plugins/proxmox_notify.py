"""PVE / PBS notification filters: desired Discord webhook targets and severity matchers vs the live config.

The desired state is group_vars/all/35_proxmox_notifications.yaml (plan live fix L2 / O1, owner decision D8). Reconciled by
maintain_pve.yaml Plays 4 (PVE, over the cluster API) and 5 (PBS, over proxmox-backup-debug api): report-only by default,
applied with pve_notify_apply / pbs_notify_apply. Unit-tested in tests/filter_plugins/test_proxmox_notify.py.

Live shapes handled (PVE API GET /cluster/notifications/..., PBS `proxmox-backup-debug api get /config/notifications/...
--output-format json`):
  webhook endpoint: {name, url, method, body: <base64>, header: ['name=X,value=<base64>', ...] or [{name, value}],
                     secret: ['name=X', ...] or [{name}] (values are never returned), comment, disable}
  matcher:          {name, mode, match-severity: [..], target: [..], comment, invert-match, disable}

Usage (Ansible):
    {{ proxmox_notify_targets | proxmox_notify_desired(bodies, url, boundary, comment) }}
    {{ desired | proxmox_notify_plan(live_webhooks, live_matchers, jobs, mode) }}
    {{ desired.endpoints[name] | proxmox_notify_endpoint_params(name, secrets, include_secrets) }}
    {{ desired.matchers[name] | proxmox_notify_matcher_params(name) }}
"""

import base64
import json
from collections.abc import Mapping

SECRET_NAMES = ('id', 'token')


def _b64(text):
    return base64.b64encode(str(text).encode('utf-8')).decode('ascii')


def _unb64(text):
    """Decode a base64 value; return it unchanged when it is not base64 (a plain value in an older format)."""
    try:
        return base64.b64decode(str(text), validate=True).decode('utf-8')
    except (ValueError, UnicodeDecodeError):
        return str(text)


def _data(value):
    """Accept parsed data or JSON text (a registered command stdout)."""
    if isinstance(value, str):
        value = value.strip()
        return json.loads(value) if value else []
    return value if value is not None else []


def _props(value):
    """One property string 'name=X,value=Y' (or a dict) as a dict."""
    if isinstance(value, Mapping):
        return dict(value)
    out = {}
    for part in str(value).split(','):
        if '=' in part:
            k, v = part.split('=', 1)
            out[k.strip()] = v.strip()
    return out


def _as_list(value):
    if value is None or value == '':
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [v for v in str(value).replace(';', ',').split(',') if v] if not isinstance(value, Mapping) else [value]


def _truthy(value):
    return str(value).lower() in ('1', 'true', 'yes')


def _matcher_name(target_name):
    return 'route-' + target_name


def proxmox_notify_desired(targets, bodies, url, boundary, comment):
    """The desired endpoints and matchers. bodies: {target name: rendered body text (CRLF line ends)}."""
    endpoints, matchers = {}, {}
    for t in targets:
        name = t['name']
        endpoints[name] = {
            'url': url,
            'method': 'post',
            'body': bodies[name],
            'headers': {'Content-Type': 'multipart/form-data; boundary=' + boundary},
            'secrets': sorted(SECRET_NAMES),
            'comment': comment,
        }
        matchers[_matcher_name(name)] = {
            'mode': 'all',
            'match-severity': [t['severity']],
            'target': [name],
            'comment': comment,
        }
    return {'endpoints': endpoints, 'matchers': matchers}


def _live_endpoint(raw):
    headers = {}
    for h in _as_list(raw.get('header')):
        p = _props(h)
        if 'name' in p:
            headers[p['name']] = _unb64(p.get('value', ''))
    secrets = sorted(_props(s).get('name', '') for s in _as_list(raw.get('secret')))
    return {
        'url': str(raw.get('url', '')),
        'method': str(raw.get('method', '')).lower(),
        'body': _unb64(raw.get('body', '')) if raw.get('body') else '',
        'headers': headers,
        'secrets': [s for s in secrets if s],
        'comment': str(raw.get('comment', '')),
        'disable': _truthy(raw.get('disable', False)),
    }


def _live_matcher(raw):
    return {
        'mode': str(raw.get('mode', 'all')),
        'match-severity': sorted(_as_list(raw.get('match-severity'))),
        'target': sorted(_as_list(raw.get('target'))),
        'comment': str(raw.get('comment', '')),
        'disable': _truthy(raw.get('disable', False)),
        'extra': sorted(k for k in ('match-field', 'match-calendar', 'invert-match') if raw.get(k)),
    }


def _endpoint_diffs(want, have):
    diffs = [k for k in ('url', 'method', 'body', 'comment') if want[k] != have[k]]
    if want['headers'] != have['headers']:
        diffs.append('header')
    missing = sorted(set(want['secrets']) - set(have['secrets']))
    if missing:
        diffs.append('secret (' + ', '.join(missing) + ' missing)')
    if have['disable']:
        diffs.append('disabled')
    return diffs


def _matcher_diffs(want, have):
    diffs = [k for k in ('mode', 'comment') if want[k] != have[k]]
    if sorted(want['match-severity']) != have['match-severity']:
        diffs.append('match-severity')
    if sorted(want['target']) != have['target']:
        diffs.append('target')
    if have['extra']:
        diffs.append('extra rules (' + ', '.join(have['extra']) + ')')
    if have['disable']:
        diffs.append('disabled')
    return diffs


def proxmox_notify_plan(desired, live_webhooks, live_matchers, jobs, mode, job_label='job', id_key='id'):
    """Compare desired with live. jobs: vzdump jobs (keyed by 'id') or PBS datastores (keyed by 'name': id_key).

    Returns create/update lists for endpoints and matchers, the jobs whose notification mode is wrong, the
    human-readable findings, and in_sync.
    """
    live_w = {w['name']: _live_endpoint(w) for w in _data(live_webhooks) if 'name' in w}
    live_m = {m['name']: _live_matcher(m) for m in _data(live_matchers) if 'name' in m}
    plan = {'create_endpoints': [], 'update_endpoints': [], 'create_matchers': [], 'update_matchers': [],
            'fix_jobs': [], 'findings': []}
    for name, want in sorted(desired['endpoints'].items()):
        if name not in live_w:
            plan['create_endpoints'].append(name)
            plan['findings'].append('webhook target %s: missing' % name)
            continue
        diffs = _endpoint_diffs(want, live_w[name])
        if diffs:
            plan['update_endpoints'].append(name)
            plan['findings'].append('webhook target %s: differs (%s)' % (name, ', '.join(diffs)))
    for name, want in sorted(desired['matchers'].items()):
        if name not in live_m:
            plan['create_matchers'].append(name)
            plan['findings'].append('matcher %s: missing' % name)
            continue
        diffs = _matcher_diffs(want, live_m[name])
        if diffs:
            plan['update_matchers'].append(name)
            plan['findings'].append('matcher %s: differs (%s)' % (name, ', '.join(diffs)))
    for job in _data(jobs):
        have = str(job.get('notification-mode') or 'auto')
        if have != mode:
            plan['fix_jobs'].append(str(job.get(id_key)))
            plan['findings'].append('%s %s: notification-mode %s, want %s' % (job_label, job.get(id_key), have, mode))
    plan['in_sync'] = not plan['findings']
    return plan


def proxmox_notify_endpoint_params(want, name, secrets=None, include_secrets=False):
    """Parameters for creating/updating a webhook target (PVE API JSON body; also the PBS CLI options).

    Body and header values are base64, as PVE and PBS store them. Secrets are only included when asked (creation,
    or a deliberate rotation): the API never returns their values, so they can't be compared.
    """
    params = {
        'url': want['url'],
        'method': want['method'],
        'body': _b64(want['body']),
        'header': ['name=%s,value=%s' % (k, _b64(v)) for k, v in sorted(want['headers'].items())],
        'comment': want['comment'],
        'disable': 0,
    }
    if name is not None:
        params['name'] = name
    if include_secrets:
        secrets = secrets or {}
        missing = [k for k in want['secrets'] if not str(secrets.get(k, ''))]
        if missing:
            raise ValueError('proxmox_notify_endpoint_params: no value for secret(s) %s' % ', '.join(missing))
        params['secret'] = ['name=%s,value=%s' % (k, _b64(secrets[k])) for k in want['secrets']]
    return params


def proxmox_notify_matcher_params(want, name=None):
    params = {'mode': want['mode'], 'match-severity': list(want['match-severity']), 'target': list(want['target']),
              'comment': want['comment'], 'disable': 0}
    if name is not None:
        params['name'] = name
    return params


def proxmox_notify_cli_args(params):
    """PBS: `proxmox-backup-manager notification ... create|update <name>` options from the same parameters as the
    PVE API (`proxmox-backup-debug api create|set` can't be used: its internal `method` collides with the webhook's).

    Every list becomes a repeated option (--header a --header b, --target x), the way the PBS CLI takes arrays.
    'name' is kept if present; the PBS tasks pass none and give the name as the positional argument instead.
    """
    args = []
    for key, value in params.items():
        if isinstance(value, list):
            for v in value:
                args += ['--' + key, str(v)]
        else:
            args += ['--' + key, str(value)]
    return args


class FilterModule:
    def filters(self):
        return {
            'proxmox_notify_desired': proxmox_notify_desired,
            'proxmox_notify_plan': proxmox_notify_plan,
            'proxmox_notify_endpoint_params': proxmox_notify_endpoint_params,
            'proxmox_notify_matcher_params': proxmox_notify_matcher_params,
            'proxmox_notify_cli_args': proxmox_notify_cli_args,
        }

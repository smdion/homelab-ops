"""The live settings of the media apps against vars/configs/records/media_apps.yaml.

Used by tasks/monitoring/media_settings_check.yaml; unit-tested in tests/filter_plugins/test_media_settings.py.

Usage (Ansible):
    {{ media_settings | media_settings_requests(media_fingerprints, media_settings_apps, locations) }}
      [{app, section, url, key}, ...]     one GET per section; `locations` = the proxy locations of the media host
    {{ app | media_settings_sections(media_settings, media_fingerprints) }}       the sections recorded for one app
    {{ results | media_settings_dumps(media_settings, media_fingerprints) }}      file dumps as if they were API answers
    {{ results | media_settings_report(media_settings, media_fingerprints) }}
      {drift: ['<app> <section>...: <what differs>', ...], record: {'<app> <section>': {count, sha256}}}

The report never holds a value that isn't recorded in media_settings: other settings, and everything in
media_fingerprints, are named by section only.
"""

import hashlib
import json
import re

from ansible.errors import AnsibleFilterError

# Not a setting: ids, free space, and what the app or the indexer itself describes.
NOISE = re.compile(r'^(id|added|capabilities|description|encoding|language|privacy|sortName|definitionName|indexerUrls|legacyUrls'
                   r'|infoLink|presets|message|supports\w*|usage_at_start)$')
SAB_CATEGORY_FIELDS = ('tvCategory', 'movieCategory', 'category')


def media_settings_requests(settings, prints, apps, locations):
    out = []
    for app, conf in apps.items():
        where = next((x for x in locations if x['path'].split()[-1] == '/' + app), None)
        if where is None:
            raise AnsibleFilterError('media_settings: no proxy location for %s' % app)
        slash = '' if '?' in conf['api'] else '/'
        for section in media_settings_sections(app, settings, prints):
            out.append({'app': app, 'section': section, 'key': conf.get('key', ''),
                        'url': 'http://%s:%s%s%s%s' % (where['upstream_app'], where['port'], conf['api'], slash, section)})
    return out


def media_settings_dumps(results, settings, prints):
    """The outputs of files/media_settings/app_settings_dump.py (loop item: the app's name) in the form of the API answers.

    A section the app no longer has is empty, so its recorded values are reported as gone.
    """
    out = []
    for result in results:
        app, found = result['item'], json.loads(result['stdout'])
        out += [{'item': {'app': app, 'section': section}, 'json': found.get(section, {})}
                for section in media_settings_sections(app, settings, prints)]
    return out


def media_settings_sections(app, settings, prints):
    return list(dict.fromkeys(list(settings.get(app, {})) + list(prints.get(app, {}))))


def _fields(item):
    """An *arr item's `fields` list ([{name, value}]) as a dict."""
    if isinstance(item, dict) and isinstance(item.get('fields'), list):
        return dict(item, fields={f['name']: f.get('value') for f in item['fields']})
    return item


def _live(result):
    app, section, body = result['item']['app'], result['item']['section'], result.get('json')
    if app == 'sabnzbd':
        body = ((body or {}).get('config') or {}).get(section)   # a wrong key is an HTTP 200 with {error: ...}
    if body is None:
        raise AnsibleFilterError('media_settings: %s returned no %s' % (app, section))
    return [_fields(x) for x in body] if isinstance(body, list) else body


def _by_name(items):
    return {str(x.get('name') or x.get('friendly_name') or x.get('path') or x.get('id')): x for x in items}


def _compare(want, have, where):
    if not isinstance(want, dict):
        return [] if want == have else ['%s: %s, recorded %s' % (where, json.dumps(have), json.dumps(want))]
    if not isinstance(have, dict):
        return ['%s: gone' % where]
    return [line for key, value in want.items() for line in
            (_compare(value, have[key], '%s.%s' % (where, key)) if key in have else ['%s.%s: gone' % (where, key)])]


def _strip(value):
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if not NOISE.match(k)}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


def fingerprint(items):
    items = [items] if isinstance(items, dict) else items
    rows = sorted(json.dumps(_strip(x), sort_keys=True) for x in items)
    return {'count': len(rows), 'sha256': hashlib.sha256('\n'.join(rows).encode()).hexdigest()}


def _category_problems(live):
    """Every category an *arr app hands to SABnzbd must exist there, or the job lands in the default folder rules."""
    known = {x['name'] for x in live.get(('sabnzbd', 'categories'), [])}
    out = []
    for (app, section), items in live.items():
        if section != 'downloadclient':
            continue
        for client in items:
            if client.get('implementation') != 'Sabnzbd':
                continue
            used = {client['fields'].get(f) for f in SAB_CATEGORY_FIELDS}
            used |= {x.get('clientCategory') for x in client.get('categories') or []}
            out += ['%s %s: category %s does not exist in SABnzbd' % (app, client['name'], c)
                    for c in sorted(used - known - {None, ''})]
    return out


def media_settings_report(results, settings, prints):
    live = {(r['item']['app'], r['item']['section']): _live(r) for r in results}
    drift, record = [], {}
    for app, sections in settings.items():
        for section, want in sections.items():
            have, where = live[(app, section)], '%s %s' % (app, section)
            want = {str(k): v for k, v in want.items()}
            if isinstance(have, list):
                have = _by_name(have)
                drift += ['%s.%s: not recorded' % (where, name) for name in have if name not in want]
            drift += _compare(want, have, where)
    for app, sections in prints.items():
        for section, want in sections.items():
            have, where = fingerprint(live[(app, section)]), '%s %s' % (app, section)
            if have != want:
                record[where] = have
                drift.append('%s: changed (%s, recorded %s)' % (where, have['count'], want.get('count')))
    return {'drift': drift + _category_problems(live), 'record': record}


class FilterModule:
    def filters(self):
        return {'media_settings_requests': media_settings_requests, 'media_settings_sections': media_settings_sections,
                'media_settings_dumps': media_settings_dumps, 'media_settings_report': media_settings_report}

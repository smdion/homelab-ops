"""filter_plugins/media_settings.py: the weekly Sonarr / Radarr / Prowlarr / SABnzbd report."""

import copy
import sys
from pathlib import Path

import pytest
import yaml
from ansible.errors import AnsibleFilterError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))

from media_settings import fingerprint, media_settings_report, media_settings_requests  # noqa: E402

CONFIG = yaml.safe_load((ROOT / 'vars/configs/records/media_apps.yaml').read_text())

SETTINGS = {'sonarr': {'downloadclient': {'SAB': {'enable': True, 'fields': {'tvCategory': 'tv'}}},
                       'config/naming': {'renameEpisodes': True},
                       'delayprofile': {1: {'usenetDelay': 45}}},
            'sabnzbd': {'categories': {'tv': {'priority': -100}}, 'misc': {'permissions': '777'}}}
INDEXERS = [{'id': 1, 'name': 'one', 'fields': [{'name': 'baseUrl', 'value': 'u'}]}, {'id': 2, 'name': 'two', 'fields': []}]
LIVE = {
    ('sonarr', 'downloadclient'): [{'id': 2, 'name': 'SAB', 'implementation': 'Sabnzbd', 'enable': True,
                                    'fields': [{'name': 'tvCategory', 'value': 'tv'}, {'name': 'username', 'value': 'hidden'}]}],
    ('sonarr', 'config/naming'): {'renameEpisodes': True, 'newInAnUpdate': 1},
    ('sonarr', 'delayprofile'): [{'id': 1, 'usenetDelay': 45}],
    ('sonarr', 'indexer'): INDEXERS,
    ('sabnzbd', 'categories'): {'config': {'categories': [{'name': 'tv', 'priority': -100}]}},
    ('sabnzbd', 'misc'): {'config': {'misc': {'permissions': '777', 'api_key': 'hidden'}}},
}


def report(live=LIVE, prints=None):
    prints = prints or {'sonarr': {'indexer': fingerprint([dict(i, fields={f['name']: f['value'] for f in i['fields']})
                                                           for i in INDEXERS])}}
    results = [{'item': {'app': a, 'section': s}, 'json': body} for (a, s), body in live.items()]
    return media_settings_report(results, SETTINGS, prints)


def changed(key, edit):
    live = copy.deepcopy(LIVE)
    edit(live[key])
    return report(live)


def test_in_sync_and_new_settings_are_no_drift():
    assert report() == {'drift': [], 'record': {}}


def test_a_changed_value_names_both_sides():
    out = changed(('sonarr', 'config/naming'), lambda x: x.update(renameEpisodes=False))
    assert out['drift'] == ['sonarr config/naming.renameEpisodes: false, recorded true']
    out = changed(('sonarr', 'delayprofile'), lambda x: x[0].update(usenetDelay=0))
    assert out['drift'] == ['sonarr delayprofile.1.usenetDelay: 0, recorded 45']


def test_a_missing_and_an_extra_client():
    out = changed(('sonarr', 'downloadclient'), lambda x: x[0].update(name='Other'))
    assert out['drift'] == ['sonarr downloadclient.Other: not recorded', 'sonarr downloadclient.SAB: gone']
    assert 'hidden' not in str(out)


def test_a_category_sabnzbd_does_not_have():
    out = changed(('sonarr', 'downloadclient'), lambda x: x[0]['fields'][0].update(value='shows'))
    assert out['drift'] == ['sonarr downloadclient.SAB.fields.tvCategory: "shows", recorded "tv"',
                            'sonarr SAB: category shows does not exist in SABnzbd']


def test_indexers_are_only_a_fingerprint():
    def edit(items):
        items[0]['fields'][0]['value'] = 'secret-url'
    out = changed(('sonarr', 'indexer'), edit)
    assert out['drift'] == ['sonarr indexer: changed (2, recorded 2)']
    assert list(out['record']) == ['sonarr indexer'] and 'secret-url' not in str(out)


def test_order_and_ids_do_not_change_a_fingerprint():
    assert fingerprint([{'id': 1, 'name': 'a'}, {'id': 2, 'name': 'b'}]) == fingerprint([{'id': 9, 'name': 'b'}, {'name': 'a'}])


@pytest.mark.parametrize('body', [None, {'error': 'API Key Incorrect'}])
def test_a_refused_read_is_an_error_not_in_sync(body):
    with pytest.raises(AnsibleFilterError):
        report({**LIVE, ('sabnzbd', 'misc'): body})


def test_requests_cover_every_recorded_section():
    locations = [{'path': '^~ /' + app, 'upstream_app': 'h', 'port': 1} for app in CONFIG['media_settings_apps']]
    locations.append({'path': '^~ /sabnzbd/api', 'upstream_app': 'x', 'port': 2})
    out = media_settings_requests(CONFIG['media_settings'], CONFIG['media_fingerprints'], CONFIG['media_settings_apps'], locations)
    urls = [r['url'] for r in out]
    assert len(urls) == len(set(urls)) == sum(len(CONFIG[k][a]) for k in ('media_settings', 'media_fingerprints')
                                              for a in CONFIG['media_settings_apps'] if a in CONFIG[k])
    assert 'http://h:1/sonarr/api/v3/config/naming' in urls
    assert any(u.startswith('http://h:1/sabnzbd/api?') and u.endswith('&section=misc') for u in urls)
    with pytest.raises(AnsibleFilterError):
        media_settings_requests(CONFIG['media_settings'], {}, CONFIG['media_settings_apps'], [])

"""The unRAID container catalog (plan PR 20a): the lists generated from it are the ones that were kept by hand, and
scripts/check_container_catalog.py catches each kind of bad entry."""

import copy
import importlib.util
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('check_container_catalog', ROOT / 'scripts/check_container_catalog.py')
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)
uc = check.uc

# The hand-kept unraid_containers lists this catalog replaced, and what ran on each host on 2026-12-26.
PRESENCE = {
    'redemption': ['immich', 'pingvin-share', 'Zipline', 'FileRun', 'OnlyOfficeDocumentServer', 'binhex-urbackup',
                   'semaphore', 'scrutiny', 'dozzle-agent', 'beszel-agent'],
    'liberty': ['jellyfin', 'plex', 'metube', 'radarr', 'sonarr', 'prowlarr', 'sabnzbd', 'transmission', 'scrutiny',
                'dozzle-agent', 'beszel-agent'],
}
NOT_WATCHED = {
    'redemption': ['immich-machine-learning', 'postgres-immich', 'redis', 'red-discordbot'],
    'liberty': ['privoxy'],
}
OLD_BACKUP_EXCLUDE = ['ansible', 'semaphore', 'mariadb', 'beszel-agent', 'dozzle-agent']
OLD_UPDATE_EXCLUDE = ['semaphore', 'mariadb', 'ansible']


def _generated(name, key):
    return yaml.safe_load((ROOT / 'vars' / 'definitions' / 'generated' / name).read_text())[key]


def _names(cat, host):
    return [uc.container_name(k, e) for k, e in uc.host_entries(cat['hosts'][host], cat['containers']).items()]


@pytest.fixture
def cat():
    return copy.deepcopy(check.load())


def test_repo_catalog_passes():
    assert check.run() == []


def test_unraid_containers_are_the_old_lists():
    hosts = _generated('host_definitions.yaml', 'host_definitions')
    assert {h: hosts[h]['unraid_containers'] for h in PRESENCE} == PRESENCE


def test_every_live_container_is_in_the_catalog(cat):
    for host in PRESENCE:
        assert sorted(_names(cat, host)) == sorted(PRESENCE[host] + NOT_WATCHED[host])


@pytest.mark.parametrize('key, old', [('backup_exclude_containers', OLD_BACKUP_EXCLUDE),
                                      ('update_exclude_containers', OLD_UPDATE_EXCLUDE)])
def test_excludes_match_the_same_containers_as_before(cat, key, old):
    """docker_stop.yaml and update_systems.yaml use the list as `grep -viE '(a|b)'`. The old lists also named ansible
    and mariadb, which run on neither unRAID host."""
    new = _generated('derived_definitions.yaml', key)
    assert new
    names = _names(cat, 'redemption') + _names(cat, 'liberty')

    def matched(patterns):
        return [n for n in names if re.search('|'.join(patterns), n, re.I)]
    assert matched(new) == matched(old)
    assert 'semaphore' in matched(new), 'the job would stop the container that is running it'


def test_no_later_file_overrides_the_generated_excludes():
    settings = [p for p in (ROOT / 'group_vars').rglob('*.yaml') if not p.is_symlink()]
    assert settings
    for path in [*(ROOT / 'vars' / 'configs').glob('*.yaml'), *settings]:
        assert not re.search(r'^(backup|update)_exclude_containers:', path.read_text(), re.M), path.name


def test_a_missing_backup_exclude_list_is_not_an_empty_one():
    text = (ROOT / 'tasks/backup/host_paths.yaml').read_text()
    assert '_docker_exclude_containers: "{{ backup_exclude_containers }}"' in text


def test_rendered_services_keep_the_live_settings(cat):
    media = check.render_stack('media_liberty', cat)
    assert media['networks'] == {'br0': {'external': True}}
    plex = media['services']['plex']
    assert plex['networks'] == {'br0': {'ipv4_address': cat['containers']['plex']['compose']['static_ip']}}
    assert plex['devices'] == ['/dev/dri:/dev/dri']
    assert plex['environment']['UMASK'] == '022'
    assert media['services']['metube']['environment']['OUTPUT_TEMPLATE'] == '%(title)s'
    photos = check.render_stack('photos', cat)
    assert photos['services']['redis']['environment']['ALLOW_EMPTY_PASSWORD'] == 'no'
    assert photos['services']['immich']['image'] == 'ghcr.io/immich-app/immich-server:v4'


def _set(cat, key, field, value):
    cat['containers'][key]['compose'][field] = value


@pytest.mark.parametrize('change, expected', [
    (lambda c: c['containers']['redis'].pop('tag'), 'redis: no tag'),
    (lambda c: c['containers']['redis'].update(stack='nope'), 'redis: unknown stack nope'),
    (lambda c: c['hosts']['liberty'].append('nope'), 'liberty: unknown unRAID stack nope'),
    (lambda c: c['hosts']['liberty'].remove('downloads'), 'stack downloads: no unRAID host runs it'),
    (lambda c: _set(c, 'redis', 'runtime', 'nvidia'), 'redis: field(s) nothing renders: compose.runtime'),
    (lambda c: c['containers']['sonarr']['compose']['labels'].pop('homelab.backup.paths'),
     'sonarr: appdata bind /mnt/user/appdata/sonarr is not under homelab.backup.paths'),
    (lambda c: c['containers']['redis']['template_values'].remove('REDIS_PASSWORD'),
     'redis: ${REDIS_PASSWORD} is in neither env: nor template_values:'),
    (lambda c: c['containers']['sonarr']['compose']['labels'].pop('homelab.restore.app'),
     "restore app sonarr: labels name [], app_definitions names ['sonarr']"),
    (lambda c: _set(c, 'redis', 'ports', ['3000:6379']), 'redemption: redis and pingvin_share share port 3000/tcp'),
    (lambda c: c['networks']['liberty'].pop('br0'),
     'liberty: plex has a static_ip but liberty has no network br0 in unraid_docker_networks'),
    (lambda c: _set(c, 'plex', 'static_ip', '192.0.2.1'), 'liberty: plex static_ip 192.0.2.1 is outside'),
    (lambda c: _set(c, 'redis', 'environment', {'A': '%bad'}), 'stack photos: does not render'),
])
def test_each_bad_entry_is_reported(cat, change, expected):
    change(cat)
    assert any(p.startswith(expected) for p in check.run(cat)), check.run(cat)

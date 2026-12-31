"""filter_plugins/backup.py: direct unit tests. (db_archive_map and its parity test against the old Jinja went with
the copied discovery blocks it served: plan PR 2 replaced them with tasks/restore/discover_archives.yaml, whose
choice is archive_pick, tested here and end to end in tests/tasks/test_discover_archives.py.)"""

import backup
import pytest


def _found(name, *files):
    """One looped ansible.builtin.find result: item + files [{path, mtime}]."""
    return {'item': name, 'files': [{'path': p, 'mtime': m} for p, m in files], 'matched': len(files)}


def test_archive_pick_newest_by_mtime():
    res = [_found('auth', ('/b/auth/backup_auth_appdata_2026-12-01.tar.gz', 100),
                  ('/b/auth/backup_auth_appdata_2026-12-08.tar.gz', 300),
                  ('/b/auth/backup_auth_appdata_2026-11-24.tar.gz', 200))]
    out = backup.archive_pick(res)
    assert out == {'picked': {'auth': '/b/auth/backup_auth_appdata_2026-12-08.tar.gz'}, 'missing': [], 'allowed': []}


def test_archive_pick_same_mtime_is_stable():
    res = [_found('a', ('/x/b.tar.gz', 5), ('/x/a.tar.gz', 5))]
    assert backup.archive_pick(res)['picked'] == {'a': '/x/b.tar.gz'}


@pytest.mark.parametrize('allow', ['vpn', ['vpn'], ' vpn , other '])
def test_archive_pick_missing_and_allowed(allow):
    res = [_found('auth', ('/b/auth/a.tar.gz', 1)), _found('vpn'), _found('media'), {'item': 'dev', 'skipped': True}]
    out = backup.archive_pick(res, allow)
    assert out['picked'] == {'auth': '/b/auth/a.tar.gz'}
    assert out['missing'] == ['media', 'dev']            # loop order; a skipped item counts as missing
    assert out['allowed'] == ['vpn']


def test_archive_pick_empty():
    assert backup.archive_pick([]) == {'picked': {}, 'missing': [], 'allowed': []}
    assert backup.archive_pick(None, '') == {'picked': {}, 'missing': [], 'allowed': []}


@pytest.mark.parametrize('a,b,same', [
    ('/b/auth/backup_auth_appdata_2026-12-01.tar.gz', '/b/auth/backup_auth_appdata_2026-11-24.tar.gz', True),
    ('/b/h/backup_h_appdata_2026-12-01.tar.gz', '/b/h/backup_h_config_2026-12-01.tar.gz', False),
    ('/b/databases/backup_ledgr_2026-12-01.sql.gz', '/b/databases/backup_ledgrdemo_2026-12-01.sql.gz', False),
    ('/b/databases/grants_2026-12-01.sql.gz', '/b/databases/grants_2026-11-01.sql.gz', True),
    ('/b/u/autobackup_9.0.114_20261201_0300_1733000000000.unf',
     '/b/u/autobackup_9.0.114_20261124_0300_1732400000000.unf', True),
    ('/b/x/backup_a_2026-12-01.tar.gz', '/b/y/backup_a_2026-12-01.tar.gz', False),       # other directory
])
def test_backup_retention_group(a, b, same):
    assert (backup.backup_retention_group(a) == backup.backup_retention_group(b)) is same


def test_backup_prune_candidates_keeps_newest_per_group():
    def f(path, mtime):
        return {'path': path, 'mtime': mtime}
    active = [f('/b/s/backup_s_2026-12-%02d.tar.gz' % d, d) for d in range(1, 9)]       # mtime = day
    stopped = [f('/b/old/backup_old_2026-01-%02d.tar.gz' % d, -100 + d) for d in range(1, 7)]
    old = [x for x in active if x['mtime'] <= 4] + stopped                                 # past the age limit
    prune = backup.backup_prune_candidates(old, active + stopped, 4)
    assert [x['path'] for x in prune] == [x['path'] for x in active if x['mtime'] <= 4] + [
        '/b/old/backup_old_2026-01-01.tar.gz', '/b/old/backup_old_2026-01-02.tar.gz']
    assert backup.backup_prune_candidates(old, active + stopped, 0) == old
    assert backup.backup_prune_candidates([], active, 4) == []


GIB = 1024 ** 3


def test_share_floor_violations_inherits_default_and_reports_each_breach():
    floors = {'default': {'min_entries': 1, 'min_gib': 0}, 'Backup': {'min_gib': 60}, 'Photos': {'min_entries': 0}}
    stats = {'Backup': {'bytes': 10 * GIB, 'entries': 300}, 'Data': {'bytes': 5, 'entries': 0},
             'Photos': {'bytes': 0, 'entries': 0}}
    assert backup.share_floor_violations(stats, floors) == ['Backup: 10.0 GiB (< 60 GiB)', 'Data: 0 entries (< 1)']


def test_share_floor_violations_ok_skip_and_unmeasured():
    floors = {'default': {'min_entries': 1}, 'Backup': {'min_gib': 60}}
    assert backup.share_floor_violations({'Backup': {'bytes': 70 * GIB, 'entries': 5}}, floors) == []
    assert backup.share_floor_violations({'Backup': {'bytes': 1, 'entries': 5}}, floors, 'Backup, Data') == []
    assert backup.share_floor_violations({'Data': {}}, floors) == ['Data: not measured']
    assert backup.share_floor_violations({'Data': {'bytes': 1, 'entries': 1}}, None) == []


# ── db_container_deps (plan Phase 1 PR 6) ────────────────────────────────────────────────────────────────────────

_ROLES = {'core': ['infra', 'databases', 'auth'], 'apps': ['infra', 'apps']}
_HOSTS = {'nas': {'unraid_containers': ['Zipline', 'immich']}, 'other': {'unraid_containers': ['sonarr']}}
_CONTAINERS = {
    'postgres': {'stack': 'databases'},
    'web': {'stack': 'auth', 'compose': {'labels': {'homelab.restore.app': 'web'}}},
    'mealie': {'stack': 'apps', 'compose': {'labels': {'homelab.restore.app': 'mealie'}}},
}


def _deps(apps, db_on=None, container='postgres'):
    return backup.db_container_deps(apps, 'pg', container, _CONTAINERS, _ROLES, _HOSTS, db_on)


def test_db_container_deps_same_stack_host_by_label_or_list():
    apps = {'web': {'stack': 'auth', 'db_config': 'pg', 'db_names': ['web']},
            'two': {'stack': 'auth', 'db_config': 'pg', 'db_names': ['two_a', 'two_b'], 'containers': ['a', 'b']}}
    assert _deps(apps) == {'two_a': ['a', 'b'], 'two_b': ['a', 'b'], 'web': ['web']}


def test_db_container_deps_cross_host_and_other_configs_and_no_containers():
    apps = {'mealie': {'stack': 'apps', 'db_config': 'pg', 'db_names': ['mealie']},            # other VM
            'zip': {'db_config': 'pg', 'db_names': ['zipline'], 'containers': ['Zipline']},    # unRAID
            'none': {'db_config': 'pg', 'db_names': ['solo']},                                 # no containers
            'dbonly': {'stack': 'auth', 'db_config': 'pg', 'db_names': ['d'], 'containers': []},
            'mysql': {'stack': 'auth', 'db_config': 'my', 'db_names': ['x'], 'containers': ['x']}}
    assert _deps(apps) == {'d': [], 'mealie': [], 'solo': [], 'zipline': []}


def test_db_container_deps_db_on_for_an_undefined_db_container():
    apps = {'immich': {'db_config': 'pg', 'db_names': ['immich'], 'containers': ['immich', 'immich-ml']},
            'sonarr': {'db_config': 'pg', 'db_names': ['sonarr-main'], 'containers': ['sonarr']}}
    assert _deps(apps, db_on='nas', container='pg-immich') == {'immich': ['immich', 'immich-ml'], 'sonarr-main': []}
    assert _deps(apps, container='pg-immich') == {'immich': [], 'sonarr-main': []}, 'unknown host: never stop'


def test_stack_db_dependents():
    apps = {'web': {'stack': 'auth', 'db_config': 'pg', 'db_names': ['web', 'web2']},
            'mealie': {'stack': 'apps', 'db_config': 'pg', 'db_names': ['mealie']},                     # other VM
            'admin': {'stack': 'databases', 'db_config': 'pg', 'db_names': ['a'], 'containers': ['postgres']}}

    def dependents(stack, servers):
        return backup.stack_db_dependents(stack, servers, apps, _CONTAINERS, _ROLES, _HOSTS)
    servers = {'pg': {'db_container_name': 'postgres'}, 'immich': {'db_container_name': 'pg-immich'}}
    assert dependents('databases', servers) == ['web']
    assert dependents('auth', servers) == []                     # no database server in this stack
    assert dependents('databases', {}) == []


def test_db_servers_in_stacks():
    servers = {'pg': {'db_container_name': 'postgres'}, 'immich': {'db_container_name': 'pg-immich'}}
    assert backup.db_servers_in_stacks(servers, ['auth', 'databases'], _CONTAINERS) == ['pg']
    # pg-immich has no container definition: in no stack, also not when no stacks are asked for
    assert backup.db_servers_in_stacks(servers, ['auth'], _CONTAINERS) == []
    assert backup.db_servers_in_stacks(servers, [], _CONTAINERS) == []


def test_db_server_names():
    apps = {'web': {'db_config': 'pg', 'db_names': ['web', 'log']}, 'two': {'db_config': 'pg', 'db_names': ['log', 'a']},
            'other': {'db_config': 'my', 'db_names': ['x']}, 'plain': {'stack': 'auth'}, 'none': {'db_config': 'pg'}}
    assert backup.db_server_names(apps, 'pg') == ['a', 'log', 'web']
    assert backup.db_server_names(apps, 'gone') == []


def _repo_config_deps(cfg):
    """The repo's own db_container_deps expression, rendered with Ansible's templar over the real definitions."""
    import definitions_views as dv
    import yaml
    from conftest import ROOT, as_data, render

    config = yaml.safe_load((ROOT / 'vars/definitions/db_servers.yaml').read_text())['db_servers'][cfg]
    import unraid_catalog as uc
    model = yaml.safe_load((ROOT / 'vars/definitions/hosts.yaml').read_text())['host_model']
    unraid = yaml.safe_load((ROOT / 'vars/definitions/unraid_container_definitions.yaml').read_text())[
        'unraid_container_definitions']
    views = dv.definitions_views(uc.with_unraid_containers(dv.resolve_profiles(model), unraid), 'l', 'e')
    variables = {
        'app_definitions': yaml.safe_load((ROOT / 'vars/definitions/app_definitions.yaml').read_text())[
            'app_definitions'],
        'container_definitions': yaml.safe_load((ROOT / 'vars/definitions/container_definitions.yaml').read_text())[
            'container_definitions'],
        'stack_roles': views['stack_roles'], 'host_definitions': views['host_definitions'],
    }
    return as_data(render(config['db_container_deps'], variables))


def test_repo_db_container_deps():
    """Today's restore stop lists. Against the hand lists PR 6 replaced, two entries changed on purpose: jellyseerr
    stops seerr and crowdsec stops crowdsec (both share core with postgres, as authentik does); airtrail and mealie
    are listed as [] (their apps run on the apps VM)."""
    assert _repo_config_deps('db_primary_postgres') == {
        'airtrail': [], 'authentik': ['authentik', 'authentik_worker'], 'crowdsec': ['crowdsec'], 'dev_ledgr': [],
        'jellyseerr': ['seerr'], 'ledgr': [], 'ledgrdemo': [], 'mealie': [],
        'prowlarr-log': [], 'prowlarr-main': [], 'radarr-log': [], 'radarr-main': [], 'sonarr-log': [],
        'sonarr-main': [], 'zipline': []}
    assert _repo_config_deps('db_primary_mariadb') == {'ansible_logging': [], 'filerun': [], 'semaphore': []}
    assert _repo_config_deps('db_secondary_postgres') == {'immich': ['immich', 'immich-machine-learning']}

"""app_definitions (the apps: of the stack files): the restore inputs match what runs (plan PR 3, audit #33, remediation #23).

docker_stop.yaml stops app_definitions `containers` by name, so a name that differs from the live unRAID container
makes a selective restore fail (immich-server against the live `immich`, filerun against `FileRun`, until 2026-12).
And the Ledgr apps have no files of their own: a restore puts back their databases and nothing else.
"""

import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import backup  # noqa: E402
import definitions  # noqa: E402

DEFS = definitions.load()
APPS, HOSTS, CONTAINERS = DEFS['app_definitions'], DEFS['host_definitions'], DEFS['container_definitions']
UNRAID = {c for h in HOSTS.values() if isinstance(h, dict) for c in h.get('unraid_containers', [])}
# Containers a docker_run app stops/starts that are not web-UI containers, so unraid_containers (the presence list
# of web UIs) does not name them. Each was checked live on its unRAID host.
NOT_WEB_UI = {'immich-machine-learning'}


def test_docker_run_app_containers_are_live_unraid_names():
    for name, app in APPS.items():
        if 'stack' in app or not app.get('containers'):
            continue  # compose-stack apps, and DB-only entries
        for container in app['containers']:
            assert container in UNRAID | NOT_WEB_UI, (
                f"app_definitions.{name}: container '{container}' is not an unraid_containers name "
                "(case-sensitive) or a known non-web-UI container")


def test_immich_and_filerun_use_live_names():
    assert APPS['immich']['containers'] == ['immich', 'immich-machine-learning']
    assert APPS['filerun']['containers'] == ['FileRun']


def test_db_container_deps_name_real_containers():
    """restore_databases.yaml stops db_container_deps by name, and since plan PR 6 it is derived from app_definitions
    (filter_plugins/backup.py; the rendered values are pinned in tests/filter_plugins/test_backup.py).
    Every app `containers` name it can produce must be a defined compose container or a live unRAID name."""
    for name, app in APPS.items():
        for container in app.get('containers') or []:
            assert container in set(CONTAINERS) | UNRAID | NOT_WEB_UI, (
                f"app_definitions.{name}: container '{container}' is neither defined nor a live unRAID name")


def _roles_with(stack):
    """The roles (VMs and hosts) whose stack list holds this stack."""
    return {r for r, d in {**DEFS['vm_definitions'], **HOSTS}.items() if stack in (d.get('stacks') or [])}


def test_apps_whose_database_is_elsewhere_name_its_host():
    """restore_app.yaml does the database work on db_host, else on the app's own host (mealie and airtrail run on apps
    with their Postgres on core, and had no db_host until 2026-12)."""
    servers = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'db_servers.yaml').read_text())['db_servers']
    checked = 0
    for name, app in APPS.items():
        if not app.get('db_names') or not ({'stack', 'containers'} & set(app)):
            continue     # no databases, or a backup-only entry (semaphore): no app restore accepts it
        cfg = servers[app['db_config']]
        server_stack = CONTAINERS.get(cfg['db_container_name'], {}).get('stack')
        beside_it = 'stack' in app and server_stack and _roles_with(app['stack']) == _roles_with(server_stack)
        if not beside_it:
            assert app.get('db_host') == cfg['db_host'], (
                f"app_definitions.{name}: its databases ({app['db_config']}) are not on the app's host; "
                f"set db_host: \"{cfg['db_host']}\"")
            checked += 1
    assert checked > 5


def test_the_ledgr_apps_are_db_only():
    ledgr = {name: app for name, app in APPS.items() if app.get('stack') == 'ledgr'}
    assert set(ledgr) == {'ledgr', 'ledgrdemo', 'dev_ledgr'}
    for name, app in ledgr.items():
        assert app.get('appdata_dir') == 'none', f"{name}: a Ledgr restore must be DB-only"
        assert app.get('db_names'), f"{name}: a DB-only app needs db_names"
        assert 'db_host' in app, f"{name}: its databases live on core, so it needs db_host"
        assert isinstance(app.get('containers'), list), f"{name}: list its own containers (may be empty)"


def test_an_app_with_its_login_in_a_config_file_names_that_config():
    """Without config_app a restore brings back the password of the day of the backup, and the app cannot sign in."""
    named = {name: app['config_app'] for name, app in APPS.items() if app.get('config_app')}
    texts = {p.stem: p.read_text() for p in (ROOT / 'vars/configs/apps').glob('*.yaml')}
    for path in (ROOT / 'templates').rglob('*.j2'):
        for stem, text in list(texts.items()):
            if str(path.relative_to(ROOT / 'templates')) in text:
                texts[stem] += path.read_text()
    found = {app: stem for stem, text in texts.items() for app in re.findall(r'app_definitions\.(\w+)\.db_password', text)}
    assert found == named == {'crowdsec': 'crowdsec', 'sonarr': 'arr', 'radarr': 'arr', 'prowlarr': 'arr'}


def test_the_config_apps_of_a_stack_and_of_an_unraid_host():
    assert backup.config_apps(APPS, stacks=['proxy', 'mealie']) == ['crowdsec']
    assert backup.config_apps(APPS, containers=['sonarr', 'FileRun']) == ['sonarr']
    assert backup.config_apps(APPS) == []

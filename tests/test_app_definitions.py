"""vars/definitions/app_definitions.yaml: the restore inputs match what runs (plan PR 3, audit #33, remediation #23).

docker_stop.yaml stops app_definitions `containers` by name, so a name that differs from the live unRAID container
makes a selective restore fail (immich-server against the live `immich`, filerun against `FileRun`, until 2026-12).
And a restore of a dev-stack app must never stop or extract the dev stack, which runs code-server.
"""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
APPS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'app_definitions.yaml').read_text())['app_definitions']
HOSTS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'host_definitions.yaml').read_text())['host_definitions']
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
    """restore_databases.yaml stops db_container_deps by name, and since plan PR 6 each DB config derives it from
    app_definitions (filter_plugins/backup.py; the rendered values are pinned in tests/filter_plugins/test_backup.py).
    Every app `containers` name it can produce must be a defined compose container or a live unRAID name."""
    defined = set(yaml.safe_load((ROOT / 'vars' / 'definitions' / 'container_definitions.yaml').read_text())[
        'container_definitions'])
    for cfg in ('db_primary_mariadb', 'db_primary_postgres', 'db_secondary_postgres'):
        text = yaml.safe_load((ROOT / 'vars' / 'configs' / f'{cfg}.yaml').read_text())['db_container_deps']
        assert "db_container_deps('%s'" % cfg in text, f'{cfg}: db_container_deps is derived, not hand-kept'
    for name, app in APPS.items():
        for container in app.get('containers') or []:
            assert container in defined | UNRAID | NOT_WEB_UI, (
                f"app_definitions.{name}: container '{container}' is neither defined nor a live unRAID name")


def test_dev_stack_apps_are_db_only():
    for name, app in APPS.items():
        if app.get('stack') == 'dev':
            assert app.get('appdata_dir') == 'none', f"{name}: a dev-stack app restore must be DB-only"
            assert app.get('db_names'), f"{name}: a DB-only app needs db_names"
            assert 'db_host' in app, f"{name}: its databases live on core, so it needs db_host"
            assert isinstance(app.get('containers'), list), f"{name}: list its own containers (may be empty)"

"""vars/definitions/db_servers.yaml is the one list of database servers: everything that names a server agrees with it."""

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import definitions  # noqa: E402


def _load(path):
    return yaml.safe_load((ROOT / path).read_text())


SERVERS = _load('vars/definitions/db_servers.yaml')['db_servers']
APPS = definitions.load()['app_definitions']


def test_every_server_has_every_key():
    keys = {'db_host', 'db_container_name', 'db_username', 'db_password', 'is_mariadb', 'is_postgres', 'backup_tmp_dir',
            'db_names', 'db_container_deps'}
    for name, server in SERVERS.items():
        assert set(server) - {'restore_last'} == keys, name
        last = [db for app in APPS.values() if app.get('db_config') == name for db in app.get('db_names', [])]
        assert set(server.get('restore_last', [])) <= set(last), name
        assert server['is_mariadb'] is not server['is_postgres'], name
        # both lists are derived, for this server
        assert server['db_names'] == "{{ app_definitions | db_server_names('%s') }}" % name
        assert "db_container_deps('%s', '%s'," % (name, server['db_container_name']) in server['db_container_deps']
    passwords = [s['db_password'] for s in SERVERS.values()]
    assert len(set(passwords)) == len(passwords), 'one vault key per server (plan L3)'


def test_each_server_has_its_job_settings_file():
    """A database job is started with the server's name as config_file: vars/configs/jobs/<name>.yaml, a link to the shared
    settings."""
    links = {p.stem: p.resolve() for p in (ROOT / 'vars/configs/jobs').glob('db_*.yaml') if p.is_symlink()}
    assert links == {name: (ROOT / 'vars/configs/jobs/db_server.yaml').resolve() for name in SERVERS}
    assert (ROOT / 'vars/configs/jobs/databases.yaml').resolve() == (ROOT / 'vars/configs/jobs/db_server.yaml').resolve()


def test_job_settings_pass_on_every_key_of_the_server():
    settings = _load('vars/configs/jobs/db_server.yaml')
    for key in set(next(iter(SERVERS.values()))) - {'restore_last'}:     # db_restore_set.yaml reads it from the server
        assert settings[key] == '{{ db_server.%s }}' % key


def test_apps_and_labels_name_known_servers():
    assert {a['db_config'] for a in APPS.values() if a.get('db_config')} == set(SERVERS)
    containers = definitions.load()['container_definitions']
    labels = {c: ((d.get('compose') or {}).get('labels') or {}).get('homelab.restore.db_config')
              for c, d in containers.items() if isinstance((d.get('compose') or {}).get('labels'), dict)}
    named = {c: v for c, v in labels.items() if v}
    assert named and set(named.values()) <= set(SERVERS), named


def test_nothing_reads_a_server_from_its_settings_file():
    """Only a job started for one server loads vars/configs/jobs/<server>.yaml (vars_files); the rest reads db_servers."""
    files = [*ROOT.glob('*.yaml'), *(ROOT / 'tasks').rglob('*.yaml'), *(ROOT / 'roles').rglob('*.yaml')]
    found = [str(f.relative_to(ROOT)) for f in files
             if any(('vars/configs/' in ln and 'db_' in ln) for ln in f.read_text().splitlines()
                    if not ln.lstrip().startswith('#'))]
    assert not found, found

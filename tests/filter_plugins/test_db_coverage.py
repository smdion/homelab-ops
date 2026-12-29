"""filter_plugins/db_coverage.py: maintain_health CHECK 41 (plan O11), database backup coverage.

New logic (no Jinja program to compare with). The inputs are shaped like the real ones: `docker ps --format
'{{.Names}}\\t{{.Image}}'` lines, the vars/configs/db_*.yaml files as Ansible renders them, and the psql / mysql
database lists. The call-site tests render the check file's own expressions with Ansible's templar.
"""

import db_coverage as dc
import health
import yaml
from conftest import ROOT, as_data, render

PS_CORE = ['postgres\tpostgres:16-alpine', 'mariadb\tlscr.io/linuxserver/mariadb:latest', 'swag\tlscr.io/linuxserver/swag',
           'pg-exporter\tprometheuscommunity/postgres-exporter:v0.15.0']
PS_REDEMPTION = ['redis\tbitnami/redis:latest',
                 'postgres-immich\tghcr.io/immich-app/postgres:16-vectorchord0.3.0-pgvectors0.2.0']
NAMES = ['db_primary_mariadb', 'db_primary_postgres', 'db_secondary_postgres']
CONFIGS = [
    {'db_host': 'core.lan', 'db_container_name': 'mariadb', 'db_username': 'root', 'db_password': 'secret',
     'db_names': ['ansible_logging', 'filerun', 'semaphore'], 'is_mariadb': True},
    {'db_host': 'core.lan', 'db_container_name': 'postgres', 'db_username': 'postgres', 'db_password': 'secret',
     'db_names': ['authentik', 'mealie'], 'is_postgres': True},
    {'db_host': 'redemption.lan', 'db_container_name': 'postgres-immich', 'db_username': 'postgres',
     'db_password': 'secret', 'db_names': ['immich'], 'is_postgres': True},
]
LIVE_CORE = {'mariadb': ['ansible_logging', 'filerun', 'information_schema', 'mysql', 'performance_schema', 'semaphore',
                         'sys'],
             'postgres': ['authentik', 'mealie', 'postgres']}


def servers(ps, host, engine_images=None):
    return dc.db_coverage_servers(ps, CONFIGS, NAMES, host, engine_images)


def test_servers_on_core():
    got = servers(PS_CORE, 'core.lan')
    assert [(s['container'], s['engine'], s['config'], s['running']) for s in got] == [
        ('mariadb', 'mariadb', 'db_primary_mariadb', True), ('postgres', 'postgres', 'db_primary_postgres', True)]
    assert all('db_password' not in s for s in got), 'no secret may reach a fact'


def test_short_host_names_match_and_exporters_are_not_servers():
    got = servers(PS_REDEMPTION, 'redemption')
    assert [(s['container'], s['engine'], s['config']) for s in got] == [
        ('postgres-immich', 'postgres', 'db_secondary_postgres')]


def test_all_covered_lists_every_database():
    row = dc.db_coverage_row(servers(PS_CORE, 'core.lan'), LIVE_CORE)
    assert row == {'check_name': 'db_backup_coverage', 'status': 'ok', 'value': 'all 5 database(s) covered',
                   'detail': 'mariadb (3): ansible_logging, filerun, semaphore; postgres (2): authentik, mealie'}


def test_uncovered_database_and_unconfigured_server():
    ps = PS_CORE + ['app-db\tpostgres:17']
    live = dict(LIVE_CORE, postgres=['authentik', 'mealie', 'newapp', 'postgres', '_restore_test_mealie'])
    row = dc.db_coverage_row(servers(ps, 'core.lan'), live)
    assert row['status'] == 'warning'
    assert row['detail'] == 'app-db: no backup config; postgres: newapp (no backup)'
    assert row['value'] == '1 of 6 database(s) without a backup, 1 database server(s) without a backup config'
    # each finding is its own alert item
    assert health.health_items(row['detail'], 'db_backup_coverage') == [
        'app-db: no backup config', 'postgres: newapp (no backup)']


def test_exclude_by_database_and_by_server():
    ps = PS_CORE + ['app-db\tpostgres:17']
    live = dict(LIVE_CORE, postgres=['authentik', 'mealie', 'scratch'])
    row = dc.db_coverage_row(servers(ps, 'core.lan'), live, ['postgres/scr*', 'app-db'])
    assert row['status'] == 'ok', row


def test_configured_server_not_running_is_left_to_docker_health():
    got = servers(['mariadb\tlscr.io/linuxserver/mariadb:latest'], 'core.lan')
    assert [(s['container'], s['running']) for s in got] == [('mariadb', True), ('postgres', False)]
    row = dc.db_coverage_row(got, {'mariadb': LIVE_CORE['mariadb']})
    assert row['status'] == 'ok' and row['value'] == 'all 3 database(s) covered'


def test_host_without_database_servers():
    assert servers(['swag\tlscr.io/linuxserver/swag'], 'apps.lan') == []
    assert dc.db_coverage_row([], {}) == {'check_name': 'db_backup_coverage', 'status': 'ok',
                                         'value': 'no databases to check', 'detail': ''}


def test_engine_images_from_the_config_are_the_defaults():
    cfg = yaml.safe_load((ROOT / 'group_vars/all/40_health.yaml').read_text())
    assert cfg['health_db_engine_images'] == dc.DEFAULT_ENGINE_IMAGES
    assert cfg['health_db_coverage_exclude'] == []


def test_combined_db_configs_are_all_database_configs():
    """Every vars/configs/db_*.yaml is a backup config the check reads (a new server needs a combined_db_configs entry)."""
    listed = yaml.safe_load((ROOT / 'group_vars/all/45_docker.yaml').read_text())['combined_db_configs']
    on_disk = sorted(p.stem for p in (ROOT / 'vars/configs').glob('db_*.yaml'))
    assert sorted(listed) == on_disk


# ── the real call sites (tasks/health/41_db_backup_coverage.yaml) ─────────────

def _tasks():
    block = yaml.safe_load((ROOT / 'tasks/health/41_db_backup_coverage.yaml').read_text())[0]
    return {t['name']: t for t in block['block'] + block['rescue']}, block


def test_check_runs_on_docker_hosts_only_and_reads_only():
    tasks, block = _tasks()
    assert 'docker_stacks' in block['when'] and 'docker_run' in block['when']
    for t in tasks.values():
        if 'ansible.builtin.command' in t or 'ansible.builtin.shell' in t:
            assert t['changed_when'] is False and t['check_mode'] is False, t['name']
    listing = tasks['List the databases of each configured database server']
    assert listing['no_log'] == '{{ _no_log }}'
    assert listing['check_mode'] is False
    cmd = listing['ansible.builtin.shell']
    assert 'SELECT datname FROM pg_database WHERE NOT datistemplate' in cmd and 'SHOW DATABASES' in cmd
    assert 'MYSQL_PWD="$DB_PASSWORD"' in cmd and 'secret' not in cmd


def test_call_site_servers_and_row():
    tasks, _ = _tasks()
    servers_expr = tasks['Work out the database servers on this host']['ansible.builtin.set_fact']['_dbcov_servers']
    variables = {'_dbcov_ps': {'stdout_lines': PS_CORE + ['app-db\tpostgres:17']}, 'combined_db_configs': NAMES,
                 'inventory_hostname': 'core.lan', 'health_db_engine_images': dc.DEFAULT_ENGINE_IMAGES}
    variables.update({'_dbcov_cfg_' + n: c for n, c in zip(NAMES, CONFIGS)})
    got = as_data(render(servers_expr, variables))
    assert got == as_data(servers(PS_CORE + ['app-db\tpostgres:17'], 'core.lan'))

    loop = as_data(render(tasks['List the databases of each configured database server']['loop'],
                          dict(variables, _dbcov_servers=got)))
    assert [s['container'] for s in loop] == ['mariadb', 'postgres']
    stdin = tasks['List the databases of each configured database server']['args']['stdin']
    assert render(stdin, dict(variables, item=loop[0])).strip() == 'DB_PASSWORD=secret'
    assert render(stdin, dict(variables, item=loop[1])).strip() == 'DB_PASSWORD='

    row_expr = tasks['Record the db_backup_coverage result']['ansible.builtin.set_fact']['host_health_issues']
    lists = {'results': [{'item': loop[0], 'stdout_lines': LIVE_CORE['mariadb']},
                         {'item': loop[1], 'stdout_lines': LIVE_CORE['postgres'] + ['newapp']}]}
    rows = as_data(render(row_expr, {'host_health_issues': [{'check_name': 'other'}], '_dbcov_servers': got,
                                     '_dbcov_lists': lists, 'health_db_coverage_exclude': []}))
    assert rows[0] == {'check_name': 'other'}
    assert rows[1]['status'] == 'warning'
    assert rows[1]['detail'] == 'app-db: no backup config; postgres: newapp (no backup)'

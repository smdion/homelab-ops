"""What was removed is not a problem, and what failed stays one until it is fixed (owner, 2026-12-27).

A deleted AMP server's last backup stayed "stale" for 60 days (Icarus01). The health run now writes what each host has
to back up (tasks/health/sync_estate_apps.yaml -> estate_apps), and v_removed_apps finds the backups of anything else.
The view's own SQL runs in SQLite here; only MariaDB's date arithmetic is replaced ("now" is day 10).
"""

import re
import sqlite3

import jinja2
import pytest
import yaml
from conftest import ROOT, as_data, render

SQL = (ROOT / 'templates/attention/attention.sql.j2').read_text()
SYNC = yaml.safe_load((ROOT / 'tasks/health/sync_estate_apps.yaml').read_text())[0]['block']
AMP = 'amp.lan'


def _statements():
    """As setup_attention.yaml does it: drop whole-line comments, then split on semicolons."""
    settings = [yaml.safe_load((ROOT / f'group_vars/all/{name}.yaml').read_text()) for name in ('40_health', '41_needs_attention')]
    semaphore = yaml.safe_load((ROOT / 'group_vars/all/42_semaphore.yaml').read_text())
    values = {**{k: v for file in settings for k, v in file.items() if not isinstance(v, str)}, 'controller_fqdn': 'c.lan',
              'semaphore_db_name': 's', 'semaphore_real_run_sql': semaphore['semaphore_real_run_sql']}
    sql = re.sub(r'(?m)^[ \t]*--[^\n]*$', '', jinja2.Environment().from_string(SQL).render(values))
    return [s.strip() for s in sql.split(';') if s.strip()]


def _attention_source(name):
    """One SELECT of v_attention's UNION ALL."""
    view = next(s for s in _statements() if s.startswith('CREATE OR REPLACE VIEW v_attention'))
    found = [p for p in view.split('UNION ALL') if "'%s', " % name in p]
    assert len(found) == 1, name
    return found[0]


def test_the_schema_splits_into_whole_statements():
    statements = _statements()
    assert all(re.match(r'(SET NAMES|CREATE|DROP) ', s) for s in statements), [s[:60] for s in statements]
    heads = ' '.join(s[:60] for s in statements)
    assert heads.index('estate_apps') < heads.index('v_removed_apps') < heads.index('v_attention')


@pytest.mark.parametrize('listed, synced, removed', [
    (['ADS01'], 10, ['Icarus01']),
    (['ADS01', 'Icarus01'], 10, []),
    (['ADS01'], 7, []),   # an old list proves nothing
    ([], 10, []),         # no list: judged by age
])
def test_removed_apps(listed, synced, removed):
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE backups (hostname, backup_level, application)')
    db.execute('CREATE TABLE estate_apps (hostname, backup_level, application, synced_at)')
    db.executemany('INSERT INTO backups VALUES (?,?,?)', [
        (AMP, 'instance', 'ADS01'), (AMP, 'instance', 'Icarus01'), (AMP, 'instance', 'Icarus01'),
        (AMP, 'host', 'PVE'), ('core.lan', 'stack', 'infra')])   # another level or host is never judged by this list
    db.executemany('INSERT INTO estate_apps VALUES (?,?,?,?)', [(AMP, 'instance', a, synced) for a in listed])
    view = next(s for s in _statements() if 'VIEW v_removed_apps' in s)
    view, n = re.subn(r'UTC_TIMESTAMP\(\) - INTERVAL 2 DAY', '8', view.replace('CREATE OR REPLACE', 'CREATE'))
    assert n == 1
    db.execute(view)
    assert [r[0] for r in db.execute('SELECT application FROM v_removed_apps ORDER BY 1')] == removed


@pytest.mark.parametrize('source, alias', [('stale_backup', 'b'), ('stale_schedule', 'b2'), ('failed_backup', 'b')])
def test_backup_sources_skip_removed_apps(source, alias):
    text = ' '.join(_attention_source(source).split())
    assert ('NOT EXISTS (SELECT 1 FROM v_removed_apps ra WHERE ra.hostname = {0}.hostname AND ra.backup_level = '
            '{0}.backup_level AND ra.application = {0}.application)').format(alias) in text


def test_size_anomaly_skips_removed_apps():
    assert 'v_removed_apps' in (ROOT / 'tasks/health/backup_size_anomaly.yaml').read_text().split('query: >-')[1]


@pytest.mark.parametrize('source', ['failed_run', 'failed_backup'])
def test_failures_have_no_time_limit(source):
    assert 'INTERVAL' not in _attention_source(source)


# ── the lists the health run writes ──────────────────────────────────────────────────────────────────────────────

def _lists(host, **extra):
    fact = next(t for t in SYNC if t['name'].startswith('Work out'))['ansible.builtin.set_fact']['_estate_apps']
    v = {'inventory_hostname': host, 'host_stacks': {'core.lan': ['infra', 'auth']}.get(host, []),
         'db_servers': {'db_a': {'db_host': 'core.lan', 'db_names': ['zipline', 'ledgr']},
                        'db_b': {'db_host': 'other.lan', 'db_names': ['immich']}}, **extra}
    return {level: as_data(render(expr, v)) for level, expr in fact.items()}


def test_lists_use_the_names_the_backup_logs():
    assert _lists('core.lan') == {'stack': ['infra', 'auth'], 'db': ['zipline-db', 'ledgr-db'], 'instance': []}
    amp = {'_amp_dirs': {'files': [{'path': '/h/.ampdata/instances/ADS01'}]},
           'backup_name': yaml.safe_load((ROOT / 'group_vars/amp.yaml').read_text())['backup_name']}
    # A vars_file would win over group_vars: a job file loaded there would name AMP's servers after that job
    gather = next(p for p in yaml.safe_load((ROOT / 'maintain_health.yaml').read_text()) if 'per-host' in p['name'])
    assert 'vars_files' not in gather
    assert _lists(AMP, **amp) == {'stack': [], 'db': [], 'instance': ['AMP — ADS01']}
    # AMP skipped (a skipped task registers a result without files) and no database server here: nothing is written
    assert not any(_lists('new.lan', _amp_dirs={'skipped': True}).values())
    for path, line in (
            ('tasks/backup/report_items.yaml',
             '''log_application: "{{ _report_prefix | default('') }}{{ _report_item[_report_key] }}"'''),
            ('tasks/backup/host.yaml', '_report_prefix: "{{ backup_name }} — "'),
            ('tasks/backup/report_combined_db.yaml', 'log_application: "{{ _db_result.db_name }}-db"')):
        assert line in (ROOT / path).read_text(), path


def test_write_replaces_only_the_levels_that_have_a_list():
    task = next(t for t in SYNC if 'ansible.mariadb.mariadb_query' in t)
    delete, insert = task['ansible.mariadb.mariadb_query']['query']
    v = {'inventory_hostname': 'core.lan', '_estate_apps': {'stack': ['infra'], 'db': ["a'b-db", 'c-db'], 'instance': []}}
    levels = {'_levels': task['vars']['_levels']}
    assert ' '.join(render(delete, v, levels).split()).endswith("AND backup_level IN ('stack', 'db')")
    rows = re.findall(r"\('core.lan', '(\w+)', '([^']*)', UTC_TIMESTAMP\(\)\)", render(insert, v, levels))
    assert rows == [('stack', 'infra'), ('db', 'ab-db'), ('db', 'c-db')]
    assert render(insert, v, levels).count('), (') == 2

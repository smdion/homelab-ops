"""filter_plugins/backup.py: equivalence with the original Jinja (dr_rebuild.yaml and build_ubuntu.yaml, which held
the same four expressions) and direct unit tests."""

import backup
import original_jinja as orig
import pytest
from conftest import as_data, call_site, render

# Registered results of the "Find latest SQL dump per database" loop: a dump path, no dump (''), or skipped.
RESULTS = [
    {'item': 'authentik', 'stdout': '/backup/databases/backup_authentik_2026-12-01.sql.gz', 'rc': 0},
    {'item': 'nextcloud', 'stdout': '', 'rc': 0},
    {'item': 'grafana', 'stdout': '/backup/databases/backup_grafana_2026-12-01.sql', 'rc': 0},
    {'item': 'ledgr', 'stdout': '/backup/databases/backup_ledgr_2026-12-02.sql.gz', 'rc': 0},
    {'item': 'semaphore', 'stdout': '/backup/databases/backup_semaphore_2026-11-30.sql', 'rc': 0},
    {'item': 'grafana', 'stdout': '/backup/databases/backup_grafana_2026-12-02.sql', 'rc': 0},   # named twice
]
NAMES = {'_db_postgres_all_names': ['authentik', 'nextcloud', 'ledgr', 'grafana'],
         '_db_mariadb_all_names': ['semaphore', 'grafana'],
         '_db_secondary_postgres_all_names': ['missing']}

CASES = {
    'typical': {'_db_dump_results': {'results': RESULTS}},
    'all-skipped': {'_db_dump_results': {'results': [{'item': 'a', 'skipped': True, 'changed': False}]}},
    'task-skipped': {'_db_dump_results': {'skipped': True, 'changed': False}},     # loop never ran: no results
    'none-found': {'_db_dump_results': {'results': [{'item': 'a', 'stdout': ''}, {'item': 'b', 'stdout': ''}]}},
}


@pytest.mark.parametrize('playbook', ['dr_rebuild.yaml', 'build_ubuntu.yaml'])
@pytest.mark.parametrize('case', sorted(CASES))
def test_db_archive_map_and_names_match_original(playbook, case):
    variables = dict(NAMES, **CASES[case])
    assert orig.DB_ARCHIVE_MAP_BUILD_UBUNTU == orig.DB_ARCHIVE_MAP          # the duplicate this removes
    want_map = as_data(render(orig.DB_ARCHIVE_MAP, variables))
    assert as_data(render(call_site(playbook, '_db_archive_map', 'db_archive_map'), variables)) == want_map
    assert backup.db_archive_map(variables['_db_dump_results'].get('results', [])) == want_map
    assert list(backup.db_archive_map(variables['_db_dump_results'].get('results', []))) == list(want_map)
    for key, original in (('_db_postgres_names', orig.DB_POSTGRES_NAMES), ('_db_mariadb_names', orig.DB_MARIADB_NAMES),
                          ('_db_secondary_postgres_names', orig.DB_SECONDARY_POSTGRES_NAMES)):
        want = render(original, variables)
        got = render(call_site(playbook, key, 'db_archive_map'), variables)
        # Ansible's intersect is set-based (no defined order), before and after: compare as sets
        assert sorted(got) == sorted(want) and len(got) == len(set(got))


def test_db_archive_map_unit():
    assert backup.db_archive_map(RESULTS) == {
        'authentik': '/backup/databases/backup_authentik_2026-12-01.sql.gz',
        'grafana': '/backup/databases/backup_grafana_2026-12-02.sql',
        'ledgr': '/backup/databases/backup_ledgr_2026-12-02.sql.gz',
        'semaphore': '/backup/databases/backup_semaphore_2026-11-30.sql',
    }
    assert backup.db_archive_map([]) == {}
    assert backup.db_archive_map([{'item': 'x', 'skipped': True}]) == {}

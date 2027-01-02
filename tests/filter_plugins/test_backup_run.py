"""backup_run and app_backup_parts: a restore takes files and databases from one backup run (restore design, rule 1).

The share is built with the real names and the real manifest writer (backup_name, backup_path, backup_manifest).
"""
import json
import os
from pathlib import Path

import backup
import backup_names as bn
import definitions
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SATURDAY, SUNDAY = 1798876800, 1798963200         # 2027-01-02 02:00 and 2027-01-03 02:00, local time
ZIPLINE = [{'kind': 'appdata', 'name': 'docker_run', 'host': 'liberty.example.lan'},
           {'kind': 'database', 'name': 'postgres.zipline', 'host': ''},
           {'kind': 'dbroles', 'name': 'postgres', 'host': ''}]


def run(base, job, hosts, rows=None):
    """One backup run: {(host, start): [(host of the file, kind, name)]}, first host first. Returns its stamp."""
    first = bn.backup_stamp(next(iter(hosts))[1])
    for (host, epoch), files in hosts.items():
        for owner, kind, name in files:
            path = Path(bn.backup_path(base, bn.backup_name(owner, kind, name, epoch)))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('%s %s %s' % (job, name, epoch))
        path = Path(bn.backup_path(base, bn.backup_name(host, 'manifest', job, epoch)))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(bn.backup_manifest(base, host, job, epoch, first, rows)))
    return first


def nightly(base, epoch):
    return run(base, 'db_primary_postgres', {('core', epoch): [('core', 'database', 'postgres.zipline'),
                                                              ('core', 'dbroles', 'postgres')]})


def weekly(base, epoch, rows=None):
    """As the unRAID containers' backup: the dumps with the first host, the app's files on the second."""
    return run(base, 'docker_run', {
        ('redemption', epoch): [('redemption', 'appdata', 'docker_run'), ('core', 'database', 'postgres.zipline'),
                                ('core', 'dbroles', 'postgres')],
        ('liberty', epoch + 1800): [('liberty', 'appdata', 'docker_run')]}, rows)


def test_files_and_databases_of_one_run_although_a_newer_dump_exists(tmp_path):
    first, night = weekly(tmp_path, SATURDAY), nightly(tmp_path, SUNDAY)
    found = bn.backup_run(tmp_path, ZIPLINE)
    assert found['run'] == first
    archive = found['files']['appdata']['docker_run']
    assert archive['host'] == 'liberty' and archive['path'].startswith(str(tmp_path / 'liberty' / 'appdata'))
    dump = found['files']['database']['zipline']                          # named without its server, as db_restore_set
    assert first in dump['path'] and dump['sha256'] == bn._sha256(dump['path'])
    assert list(found['files']['dbroles']) == ['postgres']
    assert found['newer'] == ['database postgres.zipline: ' + night, 'dbroles postgres: ' + night]
    assert found['skipped'] == ['%s: no appdata docker_run' % night]


def test_a_date_picks_the_run(tmp_path):
    old, new = weekly(tmp_path, SATURDAY), weekly(tmp_path, SUNDAY)
    assert bn.backup_run(tmp_path, ZIPLINE)['run'] == new
    for date in (old[:10], old):
        found = bn.backup_run(tmp_path, ZIPLINE, date)
        assert found['run'] == old and len(found['newer']) == 3, date
    assert bn.backup_run(tmp_path, ZIPLINE, '2026-01-01')['run'] == ''


def test_only_databases_come_from_the_newest_dump(tmp_path):
    weekly(tmp_path, SATURDAY)
    night = nightly(tmp_path, SUNDAY)
    found = bn.backup_run(tmp_path, ZIPLINE[1:])
    assert (found['run'], found['newer'], found['skipped']) == (night, [], [])


@pytest.mark.parametrize('damage,why', [
    (os.remove, 'is gone from the share'),
    (lambda p: Path(p).write_text('cut'), 'has another size than the run stored')])
def test_a_run_with_a_lost_or_cut_file_is_passed_over(tmp_path, damage, why):
    old, new = weekly(tmp_path, SATURDAY), weekly(tmp_path, SUNDAY)
    damage(bn.backup_run(tmp_path, ZIPLINE)['files']['database']['zipline']['path'])
    found = bn.backup_run(tmp_path, ZIPLINE)
    assert found['run'] == old
    assert len(found['skipped']) == 1 and found['skipped'][0].startswith(new) and why in found['skipped'][0]


def test_no_run_for_a_host_that_was_not_backed_up(tmp_path):
    weekly(tmp_path, SATURDAY)
    assert bn.backup_run(tmp_path, [dict(ZIPLINE[0], host='apps')])['run'] == ''
    assert bn.backup_run(tmp_path / 'nothing', ZIPLINE) == {'run': '', 'files': {}, 'newer': [], 'skipped': [],
                                                           'broken': []}


def test_a_reported_failure_and_an_unreadable_manifest_are_told(tmp_path):
    weekly(tmp_path, SATURDAY, [{'file': bn.backup_name('liberty', 'appdata', 'docker_run', SATURDAY + 1800),
                                 'failed': True}])
    broken = nightly(tmp_path, SUNDAY)
    name = 'core_manifest_db_primary_postgres_%s.json' % broken
    (tmp_path / 'core' / 'manifest' / name).write_text('{"format": 1')
    found = bn.backup_run(tmp_path, ZIPLINE)
    assert found['broken'] == [name]
    assert found['files']['appdata']['docker_run']['failed'] and not found['files']['database']['zipline']['failed']


SERVERS = {'pg': {'db_container_name': 'postgres', 'is_postgres': True},
           'my': {'db_container_name': 'mariadb', 'is_postgres': False}}


@pytest.mark.parametrize('app,parts', [
    ({'stack': 'auth', 'db_config': 'pg', 'db_names': ['a', 'b']},
     [('appdata', 'auth', 'core'), ('database', 'postgres.a', ''), ('database', 'postgres.b', ''), ('dbroles', 'postgres', '')]),
    ({'db_config': 'my', 'db_names': ['x']},
     [('appdata', 'docker_run', 'core'), ('database', 'mariadb.x', ''), ('dbroles', 'mariadb', '')]),
    ({'stack': 'dev', 'appdata_dir': 'none', 'db_config': 'my', 'db_names': ['x']},
     [('database', 'mariadb.x', ''), ('dbroles', 'mariadb', '')]),
    ({'stack': 'auth'}, [('appdata', 'auth', 'core')]),
])
def test_what_an_app_needs(app, parts):
    out = backup.app_backup_parts('app', {'app': app}, SERVERS, 'core')
    assert [(p['kind'], p['name'], p['host']) for p in out] == parts


def test_an_unknown_app_is_refused():
    with pytest.raises(ValueError, match='not in app_definitions'):
        backup.app_backup_parts('nope', {}, SERVERS)
    with pytest.raises(ValueError, match='not in app_definitions'):
        backup.app_restore_plan('nope', {}, {}, '/opt', '/mnt/user/appdata')


def test_what_one_run_could_not_restore(tmp_path):
    first = weekly(tmp_path, SATURDAY)
    apps = {'zipline': ZIPLINE, 'mealie': [{'kind': 'appdata', 'name': 'mealie', 'host': 'apps'}]}
    assert bn.run_gaps(tmp_path, first, {'zipline': ZIPLINE}) == []
    assert bn.run_gaps(tmp_path, first, apps) == ['mealie (the run holds nothing of it)']
    # a complete later run does not make up for this one
    weekly(tmp_path, SUNDAY)
    dump = next((tmp_path / 'core' / 'database').glob('*%s*' % first))
    dump.write_text('cut')
    assert bn.run_gaps(tmp_path, first, {'zipline': ZIPLINE}) == ['zipline (%s has another size than the run stored)' % dump.name]


def test_the_apps_of_a_run_are_those_whose_files_it_backed_up():
    """Every real app with files of its own is on one host of the two weekly backups, or it would never be checked."""
    defs = {**definitions.load(), **yaml.safe_load((ROOT / 'vars/definitions/db_servers.yaml').read_text())}
    hosts = {k: {'stacks': d.get('stacks') or [], 'containers': d.get('unraid_containers') or []}
             for k, d in {**defs['vm_definitions'], **defs['host_definitions']}.items()}
    found = backup.apps_on(defs['app_definitions'], defs['db_servers'], hosts)
    own_files = {n for n, a in defs['app_definitions'].items()
                 if a.get('appdata_dir') != 'none' and (a.get('stack') or a.get('containers'))}
    assert set(found) == own_files and {'authentik', 'sonarr', 'immich'} <= own_files
    assert {n: found[n][0]['host'] for n in ('sonarr', 'immich', 'mealie')} == {
        'sonarr': 'liberty', 'immich': 'redemption', 'mealie': 'apps'}
    one = backup.apps_on(defs['app_definitions'], defs['db_servers'], {'apps': {'stacks': ['mealie'], 'containers': []}})
    assert list(one) == ['mealie']


def plan(app):
    """The plan of a real app, from the real definitions."""
    defs = definitions.load()
    return backup.app_restore_plan(app, defs['app_definitions'],
                                   {**defs['container_definitions'], **defs['unraid_container_definitions']},
                                   '/opt', '/mnt/user/appdata')


@pytest.mark.parametrize('app,stack,containers,paths', [
    ('authentik', 'authentik', ['authentik', 'authentik_worker'], ['/opt/authentik_worker']),
    ('seerr', 'seerr', ['seerr'], ['/opt/jellyseerr']),                    # the folder kept its old name
    ('ledgr', '', ['ledgr'], []),                                          # databases only
    ('dev_ledgr', '', [], []),
    ('sonarr', '', ['sonarr'], ['/mnt/user/appdata/sonarr']),
    ('filerun', '', ['FileRun'], ['/mnt/user/appdata/filerun']),
    ('immich', '', ['immich', 'immich-machine-learning'], ['/mnt/user/appdata/immich']),    # one folder is in the other
])
def test_what_a_restore_touches(app, stack, containers, paths):
    found = plan(app)
    assert (found['stack'], found['containers'], found['paths']) == (stack, containers, paths)


def test_the_health_labels_of_an_app():
    found = plan('authentik')
    assert (found['health_status'], found['health_timeout']) == ('200', 420) and found['health_url'].startswith('http')
    assert (plan('immich')['health_url'], plan('immich')['health_timeout']) == ('', 0)    # its containers have a check
    assert (plan('filerun')['health_url'], plan('filerun')['health_status']) == ('http://localhost:7940/dav.php', '401')


def test_every_app_on_unraid_can_be_tried_alone():
    """Its containers and what they depend on, its host, and something that tells whether it works."""
    defs = definitions.load()
    own = [n for n, a in defs['app_definitions'].items() if not a.get('stack') and a.get('containers')]
    alone = {n: set(backup.app_containers_alone(n, defs['app_definitions'], defs['unraid_container_definitions'])) for n in own}
    assert alone['zipline'] == {'zipline'} and alone['filerun'] == {'filerun'}
    assert alone['immich'] == {'immich', 'immich_machine_learning', 'postgres_immich', 'redis'}
    stack_roles = {'core': ['databases']}
    for name in own:
        assert len(backup.app_hosts(name, defs['app_definitions'], stack_roles, defs['host_definitions'])) == 1, name
        assert len(plan(name)['paths']) == 1, name                       # the restore test takes one folder out of the archive
        assert plan(name)['health_url'] or name == 'immich', name


def test_an_app_whose_container_has_no_definition_is_refused():
    with pytest.raises(ValueError, match="app needs the container 'gone'"):
        backup.app_containers_alone('app', {'app': {'containers': ['x']}}, {'x': {'compose': {'depends_on': ['gone']}}})


def test_the_scheduled_appdata_backup_takes_all_apps_and_the_databases_along():
    """Without that no run ever holds an app's files and databases together."""
    templates = yaml.safe_load((ROOT / 'vars/configs/semaphore_templates.yaml').read_text())['semaphore_templates']
    scheduled = [json.loads(t['arguments']) for t in templates if t.get('playbook') == 'backup_hosts.yaml'
                 and t.get('schedule') and 'backup_set=appdata' in t.get('arguments', '')]
    assert len(scheduled) == 1 and 'with_databases=yes' in scheduled[0], scheduled
    assert 'hosts_variable=docker_run:docker_stacks' in scheduled[0], scheduled    # the VPS, in docker_stacks, comes last

"""filter_plugins/rehearsal.py: what a restored VM must have inside to count as good."""
import importlib.util

from conftest import ROOT

_spec = importlib.util.spec_from_file_location('rehearsal', ROOT / 'filter_plugins/rehearsal.py')
rh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rh)

SERVERS = {
    'pg': {'db_host': 'core.test', 'db_container_name': 'postgres', 'db_username': 'admin', 'is_postgres': True, 'db_names': ['b', 'a']},
    'my': {'db_host': 'core.test', 'db_container_name': 'mariadb', 'db_username': 'root', 'is_postgres': False, 'db_names': ['s']},
    'other': {'db_host': 'nas.test', 'db_container_name': 'postgres', 'db_username': 'x', 'is_postgres': True, 'db_names': ['i']}}
CORE = {'vm_hostname': 'core.test', 'stacks': ['databases']}
GOOD = {'databases': {'postgres/a': 3, 'postgres/b': 4, 'mariadb/s': 5}, 'failed_units': [],
        'containers': {'postgres': 'Up 2 minutes (healthy)', 'mariadb': 'Up 2 minutes'}}


def test_every_database_of_the_servers_on_this_vm_and_no_password():
    expect = rh.rehearsal_expect(CORE, SERVERS)
    assert expect == {'docker': True, 'databases': [
        {'container': 'mariadb', 'engine': 'mariadb', 'user': 'root', 'names': ['s']},
        {'container': 'postgres', 'engine': 'postgres', 'user': 'admin', 'names': ['a', 'b']}]}
    assert rh.rehearsal_expect({'vm_hostname': 'amp.test'}, SERVERS) == {'docker': False, 'databases': []}


def test_a_good_copy():
    got = rh.rehearsal_findings(GOOD, rh.rehearsal_expect(CORE, SERVERS))
    assert got == {'ok': True, 'problems': [], 'notes': [], 'summary':
                   'it boots, 3 of 3 databases answer, with 12 tables, 2 of 2 containers run'}


def test_a_database_that_is_empty_silent_or_missing_is_a_problem():
    look = dict(GOOD, databases={'postgres/a': 0, 'postgres/b': 'FATAL: database "b" does not exist'})
    got = rh.rehearsal_findings(look, rh.rehearsal_expect(CORE, SERVERS))
    assert not got['ok'] and got['problems'] == [
        'database mariadb/s: was not looked at', 'database postgres/a has no tables',
        'database postgres/b: FATAL: database "b" does not exist']


def test_containers_without_a_network_are_a_note_but_none_at_all_is_a_problem():
    expect = rh.rehearsal_expect(CORE, SERVERS)
    look = dict(GOOD, containers=dict(GOOD['containers'], swag='Exited (1) 1 minute ago', web='Up 1 minute (unhealthy)'),
                failed_units=['systemd-networkd-wait-online.service'])
    got = rh.rehearsal_findings(look, expect)
    assert got['ok'] and got['notes'] == ['not running well, which can be the missing network: swag, web',
                                          'failed services: systemd-networkd-wait-online.service']
    got = rh.rehearsal_findings(dict(GOOD, containers={}), expect)
    assert got['problems'] == ['no container runs']


def test_a_vm_without_docker_only_has_to_boot():
    got = rh.rehearsal_findings({'databases': {}, 'containers': {}, 'failed_units': []}, {'databases': [], 'docker': False})
    assert got['ok'] and got['summary'] == 'it boots'

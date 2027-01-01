"""filter_plugins/app_logins.py: which databases go to which login."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'filter_plugins'))
from app_logins import app_logins  # noqa: E402

SERVERS = {'pg': {'db_container_name': 'postgres', 'is_postgres': True},
           'nas': {'db_container_name': 'postgres-photos', 'is_postgres': True},
           'my': {'db_container_name': 'mariadb', 'is_postgres': False}}
APPS = {'books': {'stack': 'media', 'db_config': 'pg', 'db_names': ['books-main', 'books-log'], 'db_user': 'books'},
        'food': {'stack': 'home', 'db_config': 'pg', 'db_names': ['food'], 'db_user': 'food'},
        'old': {'stack': 'home', 'db_config': 'pg', 'db_names': ['old']},
        'photos': {'db_config': 'nas', 'db_names': ['food'], 'db_user': 'photos'}}


def names(**only):
    return [(x['database'], x['user']) for x in app_logins(APPS, SERVERS, **only)]


def test_a_deploy_asks_for_its_stack():
    assert names(stack='media') == [('books-main', 'books'), ('books-log', 'books')]
    assert names(stack='home') == [('food', 'food')]              # `old` still uses the superuser
    assert names(stack='none') == []


def test_a_restore_asks_for_what_it_loaded_on_that_server():
    assert names(container='postgres', databases=['food', 'old', 'books-log']) == [('books-log', 'books'), ('food', 'food')]
    assert names(container='postgres-photos', databases=['food']) == [('food', 'photos')]


def test_a_helper_comes_after_the_login_it_helps():
    apps = {'food': {**APPS['food'], 'db_parameters': ['p'], 'db_helper': {'user': 'cook', 'password': 'x'}},
            'shop': {**APPS['food'], 'db_names': ['shop'], 'db_user': 'shop', 'db_readers': ['cook', 'guest']}}
    assert [(x['user'], x['database'], x['parameters'], x['readers'], x['helper_of']) for x in app_logins(apps, SERVERS)] == [
        ('food', 'food', 'p', '', ''), ('cook', 'postgres', 'p', '', 'food'), ('shop', 'shop', '', 'cook,guest', '')]
    assert [x['user'] for x in app_logins(apps, SERVERS, databases=['shop'])] == ['shop']
    assert 'password' not in str(app_logins(apps, SERVERS))


@pytest.mark.parametrize('app', [
    {'db_config': 'my', 'db_names': ['x'], 'db_user': 'x'},
    {'db_config': 'pg', 'db_names': ['x'], 'db_user': 'postgres'},
    {'db_config': 'pg', 'db_names': ['x'], 'db_user': "a'b"},
    {'db_config': 'pg', 'db_names': ['postgres'], 'db_user': 'x'},
    {'db_config': 'pg', 'db_names': ['x"; --'], 'db_user': 'x'},
    {'db_config': 'pg', 'db_names': ['x'], 'db_user': 'x', 'db_parameters': ['a b']},
    {'db_config': 'pg', 'db_names': ['x'], 'db_user': 'x', 'db_parameters': 'not_a_list'},
    {'db_config': 'pg', 'db_names': ['x'], 'db_user': 'x', 'db_readers': ['a"b']},
    {'db_config': 'pg', 'db_names': ['x'], 'db_user': 'x', 'db_helper': {'user': 'x'}},
    {'db_config': 'pg', 'db_names': ['x'], 'db_user': 'x', 'db_helper': {'user': 'postgres'}},
], ids=['mariadb', 'superuser', 'odd-login', 'system-database', 'odd-database', 'odd-parameter', 'parameter-no-list',
        'odd-reader', 'helper-is-the-login', 'helper-is-the-superuser'])
def test_what_is_refused(app):
    with pytest.raises(ValueError):
        app_logins({'bad': app}, SERVERS)


def test_every_login_of_the_repo_is_usable():
    import yaml
    root = Path(__file__).resolve().parents[2] / 'vars/definitions'
    apps = yaml.safe_load((root / 'generated/app_definitions.yaml').read_text())['app_definitions']
    servers = yaml.safe_load((root / 'db_servers.yaml').read_text())['db_servers']
    logins = app_logins(apps, servers)
    assert all((apps[x['app']]['db_helper'] if x['helper_of'] else {'password': apps[x['app']].get('db_password')})['password'] for x in logins)
    owners = [(x['server'], x['database']) for x in logins if not x['helper_of']]
    assert len(owners) == len(set(owners)), 'two apps own one database'

"""filter_plugins/runner_deps.py: pins vs installed runner dependencies, and the CHECK 39 row.

New logic (no Jinja program to compare with). The inputs are shaped like the real command output:
`ansible-galaxy collection list -p <path> --format json` and `python -m pip list --format json`.
"""

import json

import pytest
import runner_deps as rd
import yaml
from conftest import ROOT, render

SHARED = '/etc/semaphore/collections'
GALAXY_REQ = {'collections': [{'name': 'ansible.posix', 'version': '2.2.2'},
                              {'name': 'community.general', 'version': '14.1.0'}]}
REQ_TXT = '# comment\njmespath==1.1.0\nPyMySQL==1.2.3  # inline\n\n'
PIP_OK = [{'name': 'jmespath', 'version': '1.1.0'}, {'name': 'pymysql', 'version': '1.2.3'},
          {'name': 'ansible-core', 'version': '2.20.11'}]


def galaxy_list(shared, other=None):
    """The JSON ansible-galaxy prints: one key per searched path (-p adds the shared one to the configured ones)."""
    data = {SHARED + '/ansible_collections': {k: {'version': v} for k, v in shared.items()}}
    if other is not None:
        data['/home/x/.ansible/collections/ansible_collections'] = {k: {'version': v} for k, v in other.items()}
    return json.dumps(data)


def test_everything_as_pinned():
    plan = rd.runner_deps_plan(GALAXY_REQ, REQ_TXT,
                               galaxy_list({'ansible.posix': '2.2.2', 'community.general': '14.1.0'}),
                               json.dumps(PIP_OK), SHARED)
    assert plan['drift'] == [] and not plan['collections_drift'] and not plan['pip_drift']
    assert rd.runner_deps_health_row(plan) == {
        'check_name': 'runner_dependencies', 'status': 'ok', 'value': '2 collections, 2 packages as pinned',
        'detail': ''}


def test_only_the_shared_path_counts():
    """A pinned version present in another path (a template home, the image bundle) does not satisfy the pin."""
    plan = rd.runner_deps_plan(GALAXY_REQ, REQ_TXT, galaxy_list({}, other={'ansible.posix': '2.2.2',
                                                                          'community.general': '14.1.0'}),
                               PIP_OK, '/etc/x/../semaphore/collections/')
    assert plan['collections'] == ['ansible.posix: missing, pinned 2.2.2',
                                   'community.general: missing, pinned 14.1.0']
    assert plan['collections_drift'] and not plan['pip_drift']


def test_version_drift_and_pip_name_normalization():
    pip = [{'name': 'jmespath', 'version': '1.0.1'}, {'name': 'PyMySQL', 'version': '1.2.3'}]
    plan = rd.runner_deps_plan(GALAXY_REQ, REQ_TXT,
                               galaxy_list({'ansible.posix': '2.2.2', 'community.general': '13.0.1'}), pip, SHARED)
    assert plan['drift'] == ['community.general: 13.0.1, pinned 14.1.0', 'jmespath (pip): 1.0.1, pinned 1.1.0']
    row = rd.runner_deps_health_row(plan)
    assert row['status'] == 'check_warning' and row['value'] == '2 differ from the pins'
    assert row['detail'] == 'community.general: 13.0.1, pinned 14.1.0; jmespath (pip): 1.0.1, pinned 1.1.0'


def test_first_run_no_shared_dir_and_missing_package():
    plan = rd.runner_deps_plan(GALAXY_REQ, 'requests_ntlm==1.3.0', '', [], SHARED)
    assert plan['pip'] == ['requests_ntlm (pip): missing, pinned 1.3.0']
    assert len(plan['collections']) == 2


def test_ranges_are_reported_as_not_pinned():
    req = {'collections': [{'name': 'a.b', 'version': '>=1.0.0'}, 'c.d']}
    plan = rd.runner_deps_plan(req, 'x>=1\ny==2', galaxy_list({}), [{'name': 'y', 'version': '2'}], SHARED)
    assert plan['unpinned'] == ['a.b: not pinned exactly', 'c.d: not pinned exactly', 'x (pip): not pinned exactly']
    assert not plan['collections_drift'] and not plan['pip_drift']
    assert rd.runner_deps_health_row(plan)['status'] == 'check_warning'


def test_not_applicable_row():
    assert rd.runner_deps_health_row({'applicable': False, 'drift': []}) == {
        'check_name': 'runner_dependencies', 'status': 'ok', 'value': 'not on the Semaphore runner', 'detail': ''}


def test_repo_pins_are_exact():
    """The pins the runner, CI and dev install: every collection and package has one exact version."""
    req = yaml.safe_load((ROOT / 'galaxy-requirements.yaml').read_text())
    txt = (ROOT / 'requirements.txt').read_text()
    plan = rd.runner_deps_plan(req, txt, '{}', [], SHARED)
    assert plan['unpinned'] == []
    assert plan['pinned']['collections'] >= 5 and plan['pinned']['pip'] >= 5


def test_ansible_mysql_stays_below_6():
    """ansible.mysql 6.0.0 drops MariaDB, which every DB task here uses: bump to 6.x only after the ansible.mariadb move.

    Until then the 5.x collection warns "MariaDB has been detected: its support will be dropped in 6.0.0" in every
    run that touches MariaDB; Maintain — Ansible [Health] CHECK 1 lists it as actionable on purpose.
    """
    req = yaml.safe_load((ROOT / 'galaxy-requirements.yaml').read_text())
    pins = rd.runner_collection_pins(req)
    if 'ansible.mysql' not in pins:
        return   # the move to ansible.mariadb is done; nothing left to guard
    major = int(str(pins['ansible.mysql']).split('.')[0])
    assert major < 6, (
        'galaxy-requirements.yaml pins ansible.mysql %s: 6.0.0 drops MariaDB support, and every DB task here talks '
        'to MariaDB. Move those tasks to the ansible.mariadb collection first, then remove ansible.mysql.'
        % pins['ansible.mysql'])


def test_no_semaphore_auto_install_file():
    """Semaphore auto-installs these per template from Galaxy at run time; the pins live in galaxy-requirements.yaml."""
    for rel in ('requirements.yml', 'collections/requirements.yml', 'roles/requirements.yml'):
        assert not (ROOT / rel).exists(), rel


@pytest.mark.parametrize('current,latest,lag', [
    ('2.20.11', '2.20.11', 'ok'), ('2.20.11', '2.20.12', 'yellow'), ('2.20.11', '2.21.0', 'red'),
    ('v2.17.30', 'v3.0.0', 'red'), ('v2.17.30', '2.17.31', 'yellow'),
    ('3.0.0', '2.21.5', 'ok'),            # ahead: comparing the minor number alone called this behind
    ('2.9.0', '2.10.0', 'red'),           # numbers, not text
    ('12.4.0', '0.0.0', 'ok'),
])
def test_version_lag(current, latest, lag):
    assert rd.version_lag(current, latest) == lag


@pytest.mark.parametrize('current,latest', [('unknown', '1.2.3'), ('1.2.3', 'unknown'), ('1.2', '1.2.3'), (None, '1.2.3')])
def test_version_lag_refuses_what_it_cannot_read(current, latest):
    with pytest.raises(ValueError, match='not an x.y.z version'):
        rd.version_lag(current, latest)


def test_filters_render_in_ansible():
    expr = ("{{ req | runner_deps_plan(txt, coll, pip, path) | runner_deps_health_row }}")
    got = render(expr, {'req': GALAXY_REQ, 'txt': REQ_TXT, 'coll': galaxy_list({'ansible.posix': '2.2.2'}),
                        'pip': json.dumps(PIP_OK), 'path': SHARED})
    assert got['status'] == 'check_warning'
    assert got['detail'] == 'community.general: missing, pinned 14.1.0'

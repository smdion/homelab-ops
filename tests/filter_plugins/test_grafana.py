"""filter_plugins/grafana.py and the Grafana provisioning wiring (plan O6), on the real grafana/grafana.json."""

import copy
import json
import re
import sys
from pathlib import Path

import pytest
import yaml
from ansible.errors import AnsibleFilterError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
from grafana import (  # noqa: E402
    BACKUP_PANEL, _panels, grafana_dashboard, grafana_provision_drift, grafana_query_body, grafana_query_errors,
)

REPO = json.loads((ROOT / 'grafana' / 'grafana.json').read_text())
CONFIG = yaml.safe_load((ROOT / 'vars' / 'configs' / 'apps' / 'grafana.yaml').read_text())
UID = CONFIG['grafana_datasource']['uid']


def backup_steps(dash):
    panel = next(p for p in _panels(dash['panels']) if p.get('title') == BACKUP_PANEL)
    return [s['value'] for o in panel['fieldConfig']['overrides'] for prop in o['properties']
            if prop['id'] == 'thresholds' for s in prop['value']['steps']]


def test_backup_colours_come_from_the_arguments_and_nothing_else_changes():
    before = copy.deepcopy(REPO)
    out = grafana_dashboard(REPO, '10', 20)
    assert backup_steps(out) == [0, 10, 20]
    assert REPO == before
    assert grafana_dashboard(out, *backup_steps(REPO)[1:]) == {k: v for k, v in REPO.items() if k != 'id'}


@pytest.mark.parametrize('warn,crit', [(0, 5), (10, 10), (20, 10)])
def test_bad_thresholds_fail(warn, crit):
    with pytest.raises(AnsibleFilterError):
        grafana_dashboard(REPO, warn, crit)


def test_a_renamed_backup_panel_fails_instead_of_keeping_old_colours():
    dash = copy.deepcopy(REPO)
    next(p for p in _panels(dash['panels']) if p.get('title') == BACKUP_PANEL)['title'] = 'Backups'
    with pytest.raises(AnsibleFilterError, match='found 0'):
        grafana_dashboard(dash, 10, 20)


def test_query_body_has_every_panel_query_and_no_variable_left():
    body = grafana_query_body(REPO, UID)
    want = sum(1 for p in _panels(REPO['panels']) for t in p.get('targets') or [] if t.get('rawSql'))
    refs = [q['refId'] for q in body['queries']]
    assert want > 30 and len(refs) == want == len(set(refs))
    assert all(q['datasource']['uid'] == UID for q in body['queries'])
    assert not [q['rawSql'] for q in body['queries'] if re.search(r'\$\{?\w', q['rawSql'])]
    assert any("hostname IN ('-')" in q['rawSql'] for q in body['queries'])


def test_query_errors_name_the_panel_and_count_a_missing_answer():
    refs = [q['refId'] for q in grafana_query_body(REPO, UID)['queries']]
    ok = {'results': {r: {'status': 200, 'frames': []} for r in refs}}
    assert grafana_query_errors(ok, REPO) == []
    bad = copy.deepcopy(ok)
    bad['results']['P102_A'] = {'status': 400, 'error': 'Error 1271: Illegal mix of collations'}
    del bad['results']['P104_A']
    assert grafana_query_errors(bad, REPO) == [
        'Critical: no answer', 'Needs Attention: Error 1271: Illegal mix of collations']
    assert len(grafana_query_errors({}, REPO)) == len(refs)


def test_provision_drift():
    live = {'meta': {'provisioned': True}, 'dashboard': {**copy.deepcopy(REPO), 'id': 74, 'version': 21}}
    assert grafana_provision_drift(live, REPO) == []
    live['meta']['provisioned'] = False
    live['dashboard']['title'] = 'changed'
    assert grafana_provision_drift(live, REPO) == ['the dashboard is not provisioned', 'title differs']
    assert grafana_provision_drift({}, REPO)


def test_dashboard_variable_and_container_match_the_config():
    """The dashboard's datasource variable names the fixed uid, and the container has the env var and both mounts."""
    current = next(v['current'] for v in REPO['templating']['list'] if v['type'] == 'datasource')
    assert current == {'text': CONFIG['grafana_datasource']['name'], 'value': UID}
    text = (ROOT / 'vars' / 'definitions' / 'generated' / 'container_definitions.yaml').read_text()
    grafana = yaml.safe_load(text)['container_definitions']['grafana']
    env = CONFIG['grafana_datasource_password_env']
    assert grafana['env'][env] == '{{ vault_logging_db_password }}'
    assert grafana['compose']['environment'][env] == '${%s}' % env
    base = CONFIG['grafana_provisioning_dir'].replace('/opt/', '${APPSDIR}/')
    for sub in ('datasources', 'dashboards'):
        assert '%s/%s:/etc/grafana/provisioning/%s:ro' % (base, sub, sub) in grafana['compose']['volumes']


def test_homepage_links_to_the_dashboard():
    links = re.findall(r'https://grafana\.[^"]*/d/([^"/]+)', (ROOT / 'vars' / 'configs' / 'apps' / 'homepage.yaml').read_text())
    assert links and set(links) == {REPO['uid']}


def test_homepage_and_grafana_show_the_whole_needs_attention_list():
    """Both read v_attention. Homepage cut it at 12 items; Grafana hides the hosts its host picker does not know."""
    config = yaml.safe_load((ROOT / 'vars' / 'configs' / 'apps' / 'homepage.yaml').read_text())
    tile = next(e for e in config['homepage_externals'] if e['name'] == 'Open Items')
    assert 'limit' not in tile['widget']['mappings']
    picker = next(v for v in REPO['templating']['list'] if v['name'] == 'hostname')
    assert 'SELECT DISTINCT hostname FROM v_attention' in picker['query']


def test_a_changed_uid_removes_the_old_file_before_its_dashboard():
    """The shared steps remove what is left in the folder and then reload; only after that can the dashboard go."""
    config = yaml.safe_load((ROOT / 'vars/configs/apps/grafana.yaml').read_text())['app_config']
    assert config['owned'][0]['pattern'] == '*.json'
    assert config['owned'][0]['path'] + '/{{ grafana_dashboard_json.uid }}.json' in [f['dest'] for f in config['files']]
    assert config['services'][0]['steps'] == 'tasks/config/grafana_reload.yaml'
    assert config['after'] == 'tasks/config/grafana_check.yaml'
    check = yaml.safe_load((ROOT / config['after']).read_text())[0]['block']
    delete = next(t for t in check if t['name'] == 'Delete the dashboards of an earlier uid')
    assert '_config_leftovers' in delete['loop']

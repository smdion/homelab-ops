"""The live Needs Attention feed (files/attention/attention_feed.py) writes EXACTLY what maintain_health writes.

Homepage's counts and Open Items tiles read attention.json; two writers produce it: the attention-feed-writer container
every minute and tasks/health/report_attention_feed.yaml (maintain_health Play 3, the fallback). Every case here renders
that task's own "Build the feed" expression with Ansible's templar on the same rows the script gets, passes it through
to_nice_json (the copy task's content), and compares the bytes with the script's file. Only `generated` differs (each
takes its own clock), so it is pinned to the same value before comparing.

No MariaDB in CI and nothing live is touched: the DB read is a stub. The container's compose block and .env are
rendered with the repo's compose.j2 and env.j2 (roles/docker_stacks/templates/).
"""

import datetime
import importlib.util
import json
import os
import re
import stat
from pathlib import Path

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import filter_loader, init_plugin_loader
from ansible.template import Templar, trust_as_template

ROOT = Path(__file__).resolve().parents[2]
init_plugin_loader()
filter_loader.add_directory(str(ROOT / 'filter_plugins'))

_spec = importlib.util.spec_from_file_location('attention_feed', ROOT / 'files' / 'attention' / 'attention_feed.py')
feed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(feed)

TASK_FILE = ROOT / 'tasks' / 'health' / 'report_attention_feed.yaml'
GENERATED = '2026-12-09T12:34:56Z'


def _tasks():
    block = yaml.safe_load(TASK_FILE.read_text())[0]['block']
    return {t['name']: t for t in block}


TASKS = _tasks()


def render(expr, variables):
    return Templar(loader=DataLoader(), variables=variables).template(trust_as_template(expr))


def ansible_file(rows):
    """attention.json as the health task writes it: its set_fact expression, then the copy task's content."""
    feed_expr = TASKS['Build the feed']['ansible.builtin.set_fact']['_attention_feed']
    content = TASKS['Write attention.json']['ansible.builtin.copy']['content']
    doc = render(feed_expr, {'_attention_rows': {'query_result': [rows]}})
    assert isinstance(doc, dict), doc
    doc = dict(doc, generated=GENERATED)
    return render(content, {'_attention_feed': doc})


def script_file(rows, tmp_path):
    out = tmp_path / 'attention.json'
    assert feed.cycle(fetch=lambda: rows, out=str(out))
    doc = json.loads(out.read_text())
    doc['generated'] = GENERATED
    return feed.render(doc), out


def row(severity, source, host, item, value, detail, checked='2026-12-09T06:00:00Z'):
    hostname = host + '.example.internal'
    return {'severity': severity, 'source': source, 'hostname': hostname, 'host': host, 'item': item,
            'title': '%s · %s' % (host, item.replace('_', ' ')), 'value': value, 'detail': detail,
            'checked': checked}


CASES = {
    'no rows': [],
    'critical and warning': [
        row('critical', 'failed_run', 'redemption', 'Backup — Apps', 'error', 'run #4711: rsync failed | exit 23'),
        row('critical', 'health', 'core', 'disk_root', '93%', None),
        row('warning', 'image_update', 'apps', 'homepage', 'v1.2.0 → v1.3.0', 'ghcr.io/gethomepage/homepage'),
        row('warning', 'stale_update', 'dev', 'apt', '15d', 'no apt update seen since 2026-11-24 UTC'),
    ],
    'long detail truncated': [
        row('warning', 'maintenance', 'core', 'drift', 'warning', 'x' * 200),
        row('warning', 'maintenance', 'apps', 'drift_words', 'warning', ' '.join(['finding'] * 40)),
    ],
    'detail within the truncate leeway': [
        row('warning', 'maintenance', 'core', 'at_130', 'w', 'a' * 130),
        row('warning', 'maintenance', 'core', 'at_135', 'w', 'b' * 135),
        row('warning', 'maintenance', 'core', 'at_136', 'w', 'c' * 136),
    ],
    'empty and null value': [
        row('warning', 'stale_schedule', 'redemption', 'Backup — Weekly', '', 'no run in 8 days'),
        row('warning', 'stale_schedule', 'redemption', 'Backup — Monthly', None, None),
        row('critical', 'health', 'apps', 'no_detail', 'down', ''),
        row('warning', 'health', 'core', 'nothing', '', ''),
    ],
    'non-ascii text': [
        row('critical', 'failed_restore', 'core', 'gitea_restore', 'failed', 'Ünïcödé — détail «quoted» "and" \\ '),
    ],
}


@pytest.mark.parametrize('name', list(CASES))
def test_same_file_as_the_health_task(name, tmp_path):
    rows = CASES[name]
    mine, _ = script_file(rows, tmp_path)
    assert mine == ansible_file(rows)


def test_shape_and_values(tmp_path):
    rows = CASES['critical and warning'] + CASES['long detail truncated'] + CASES['empty and null value']
    _, out = script_file(rows, tmp_path)
    doc = json.loads(out.read_text())
    assert sorted(doc) == ['critical', 'generated', 'items', 'total', 'warning']
    assert re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ', doc['generated'])
    for key in ('total', 'critical', 'warning'):
        assert type(doc[key]) is int            # Homepage formats the counts as numbers
    assert (doc['total'], doc['critical'], doc['warning']) == (len(rows), 3, len(rows) - 3)
    by_item = {i['item']: i for i in doc['items']}
    assert by_item['Backup — Apps']['title'] == '❌ redemption · Backup — Apps'
    assert by_item['homepage']['title'] == '⚠️ apps · homepage'
    assert by_item['disk_root']['info'] == '93%'                       # no detail: the value
    assert by_item['drift']['info'] == 'x' * 129 + '…'                 # 130 chars, ellipsis included
    assert len(by_item['drift_words']['info']) == 130
    assert by_item['Backup — Monthly']['value'] == ''                  # NULL value -> ''
    assert by_item['Backup — Monthly']['info'] == ''
    assert by_item['nothing']['value'] == '' and by_item['nothing']['info'] == ''
    assert [i['item'] for i in doc['items']] == [r['item'] for r in rows]  # the DB's ORDER BY, kept as is


def test_no_rows_placeholder(tmp_path):
    _, out = script_file([], tmp_path)
    doc = json.loads(out.read_text())
    assert (doc['total'], doc['critical'], doc['warning']) == (0, 0, 0)
    assert doc['items'] == [{'title': '✅ nothing needs attention', 'value': '', 'severity': 'ok'}]


def test_truncate_matches_jinja():
    for n in (0, 1, 129, 130, 131, 135, 136, 300):
        s = 'w' * n
        assert feed.truncate(s) == render("{{ s | truncate(130, true, '…') }}", {'s': s}), n


def test_same_query_as_the_health_task():
    query = TASKS['Read the open Needs Attention items']['ansible.mariadb.mariadb_query']['query']
    assert ' '.join(query.split()) == ' '.join(feed.QUERY.split())


def test_atomic_write(tmp_path, monkeypatch):
    out = tmp_path / 'attention.json'
    out.write_text('old\n')
    seen = []
    real_replace = os.replace

    def replace(src, dst):
        # At the swap the new content is complete in a temp file in the same directory, and the old file is intact.
        seen.append((Path(src).parent, json.loads(Path(src).read_text())['total'], Path(dst).read_text()))
        real_replace(src, dst)

    monkeypatch.setattr(feed.os, 'replace', replace)
    feed.write(feed.build(CASES['critical and warning']), str(out))
    assert seen == [(tmp_path, 4, 'old\n')]
    assert json.loads(out.read_text())['total'] == 4
    assert stat.S_IMODE(out.stat().st_mode) == 0o644                   # nginx must read it
    assert [p.name for p in tmp_path.iterdir()] == ['attention.json']   # no temp file left


def test_failed_write_leaves_the_old_file(tmp_path, monkeypatch):
    out = tmp_path / 'attention.json'
    out.write_text('old\n')

    def boom(*_args):
        raise OSError('disk full')

    monkeypatch.setattr(feed.os, 'replace', boom)
    with pytest.raises(OSError):
        feed.write(feed.build([]), str(out))
    assert out.read_text() == 'old\n'
    assert [p.name for p in tmp_path.iterdir()] == ['attention.json']


def test_db_error_keeps_the_last_good_file(tmp_path, capsys):
    out = tmp_path / 'attention.json'
    assert feed.cycle(fetch=lambda: CASES['critical and warning'], out=str(out))
    before = out.read_bytes()
    mtime = out.stat().st_mtime_ns

    def down():
        raise ConnectionError("(2003, \"Can't connect to MySQL server\")")

    assert feed.cycle(fetch=down, out=str(out)) is False
    assert out.read_bytes() == before and out.stat().st_mtime_ns == mtime   # untouched: the healthcheck sees its age
    assert 'DB error' in capsys.readouterr().err


def test_build_uses_utc_now():
    doc = feed.build([], now=datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc))
    assert doc['generated'] == '2026-01-02T03:04:05Z'


# ── the container definition, rendered with the repo's templates ────────────────────────────────────────────────

DEFS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'generated' / 'container_definitions.yaml').read_text())
CONTAINERS = DEFS['container_definitions']
STACKS = yaml.safe_load((ROOT / 'vars/definitions/generated/stack_definitions.yaml').read_text())['stack_definitions']
SECRETS = yaml.safe_load((ROOT / 'vars' / 'secrets.yaml.example').read_text())


def _trust(value):
    """Vars-file values as Ansible holds them: strings are templates, rendered when used."""
    if isinstance(value, str):
        return trust_as_template(value)
    if isinstance(value, dict):
        return {k: _trust(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_trust(v) for v in value]
    return value


def _template(name, containers):
    variables = dict(SECRETS, container_definitions=_trust(containers), stack_definitions=_trust(STACKS),
                     _current_stack='homepage',
                     inventory_hostname='apps', docker_mem_limit='1g', docker_restart='unless-stopped',
                     docker_tz='UTC', docker_puid=1000, docker_pgid=1000, docker_umask='022',
                     docker_appsdir='/opt')
    return render((ROOT / 'roles' / 'docker_stacks' / 'templates' / name).read_text(), variables)


FEEDS = {k: CONTAINERS[k] for k in ('attention-feed', 'attention-feed-writer')}


def test_compose_block():
    compose = yaml.safe_load(_template('compose.j2', FEEDS))
    svc = compose['services']['attention-feed-writer']
    assert svc['container_name'] == 'attention-feed-writer'
    assert svc['image'] == '${ATTENTION_FEED_WRITER_IMAGE}:${ATTENTION_FEED_WRITER_TAG}'
    sh, flag, script = svc['command']
    assert (sh, flag) == ('sh', '-c')
    assert '--require-hashes -r /app/requirements.txt' in script
    assert script.endswith('&& exec python -u /app/attention_feed.py')
    assert svc['environment']['DB_PASSWORD'] == '${ATTENTION_DB_PASSWORD}'     # the secret stays in .env
    assert svc['environment']['OUT'] == '/data/attention.json'
    assert int(svc['environment']['INTERVAL']) == 60
    # The writer and nginx share the directory; nginx only reads it.
    assert '${APPSDIR}/attention:/data' in svc['volumes']
    assert '${APPSDIR}/attention:/usr/share/nginx/html:ro' in compose['services']['attention-feed']['volumes']
    for f in CONTAINERS['attention-feed-writer']['copy_files']:
        assert (ROOT / f['src']).is_file()
        assert any(v.startswith(f['dest'] + ':/app/') and v.endswith(':ro') for v in svc['volumes'])
    assert svc['labels']['homelab.deploy_check'] == "python -c 'import pymysql'"
    # Healthcheck: fails when attention.json is older than 3 x INTERVAL.
    test = svc['healthcheck']['test']
    assert test[0] == 'CMD-SHELL' and "getmtime('/data/attention.json')<180" in test[1]


def test_env_file():
    env = _template('env.j2', FEEDS)
    lines = dict(line.split('=', 1) for line in env.splitlines() if '=' in line and not line.startswith('#'))
    # env.j2 quotes every value (plan B6); these are single-quoted literals, which compose reads without the quotes
    assert all(v.startswith("'") and v.endswith("'") for v in lines.values())
    lines = {k: v[1:-1] for k, v in lines.items()}
    assert lines['ATTENTION_FEED_WRITER_IMAGE'] == 'python'
    for key in ('host', 'port', 'user', 'password', 'name'):
        assert lines['ATTENTION_DB_' + key.upper()] == str(SECRETS['vault_logging_db_' + key])


def test_requirements_pinned_by_hash():
    text = (ROOT / 'files' / 'attention' / 'attention_feed.requirements.txt').read_text()
    assert re.search(r'^PyMySQL==\d+\.\d+\.\d+ \\$', text, re.M)
    assert len(re.findall(r'--hash=sha256:[0-9a-f]{64}', text)) >= 1
